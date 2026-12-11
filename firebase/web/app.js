// =====================================================================================================================
// Stride web app (Firebase Hosting, one ES module, no build step)
//
// Views
//   Home    sensors (battery, storage, link), sync state, last run and its top insight
//   Run     guided session: checklist -> Prepare -> Calibrate (live tilt per node) -> hops -> live run -> Stop
//   Runs    list of published runs; each opens an analysis dashboard recomputed in the browser from the per-stride
//           table, with shared filters (leg, running only, smoothing, outliers, orientation filter, time window)
//   Trends  metrics across runs, and against sleep, HRV, temperature and pace
//   Lab     engineering tools: node diagnostics and commands, live 3D body model, step-detection tests, calibration
//           protocols, data import and run management
//   Settings targets, Google Health connection, export, account
//
// Data (Realtime Database, europe-west1; every path is owner-only in database.rules.json)
//   /live            status of all three nodes, written by the hub every 2 s (10 s while running)
//   /control/cmd     commands to the hub (the hub polls it); /control/ack its acknowledgements
//   /uploads/<sid>   per-node upload progress and manifests; /uploads/<sid>/processed = analysis progress
//   /stepstream      live foot contacts relayed by the hub; /pose = 10 Hz body pose while Lab > Live is open
//   /phonemarks      Start / Stop / calibration marks stamped with the phone clock (work without signal)
//   /steptests       saved step-detection tests;  /profile/targets  the runner's targets
//   /runs/<sid>      published run summaries (Cloud Function or tools/publish_run.py); demo runs carry demo: true
//   /server          heartbeat of the laptop analysis service (tools/stride_server.py), if it is running
// Listeners are attached once the owner signs in (startListeners) and every change re-renders the current view.
// =====================================================================================================================
import { initializeApp } from "https://www.gstatic.com/firebasejs/10.12.2/firebase-app.js";
import { getAuth, GoogleAuthProvider, signInWithPopup, signInWithRedirect, onAuthStateChanged, signOut }
  from "https://www.gstatic.com/firebasejs/10.12.2/firebase-auth.js";
import { getDatabase, ref, onValue, set, push, remove, update, query as rquery, orderByKey, startAfter, onChildAdded }
  from "https://www.gstatic.com/firebasejs/10.12.2/firebase-database.js";
import { firebaseConfig } from "./firebase-config.js";

const app = initializeApp(firebaseConfig);
const auth = getAuth(app);
const rtdb = getDatabase(app);

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ROLES = [
  { key: "hub", name: "Pelvis hub", short: "Hub", bytesPerS: 104 * 16, img: "img/hub.webp" },
  { key: "shinL", name: "Left shin", short: "Left", bytesPerS: 208 * 16 + 40, img: "img/shinL.webp" },
  { key: "shinR", name: "Right shin", short: "Right", bytesPerS: 208 * 16 + 100 * 8 + 40, img: "img/shinR.webp" },
];
let live = null;
let runs = {};               // /runs
let cloudMarks = {};         // /phonemarks
let uploads = {};            // /uploads (node sync progress + server processing state)
let server = null;           // /server heartbeat from tools/stride_server.py
let unsubs = [];
const pendingCmds = new Map();
const LS = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
};

// ---------------------------------------------------------------- targets (Settings)
const TARGET_DEFAULTS = { cadence: 170, drop: 7, width: 5, sym: 10 };
let targets = { ...TARGET_DEFAULTS, ...LS.get("strideTargets", {}) };

// ---------------------------------------------------------------- navigation
const VIEWS = ["home", "run", "history", "detail", "trends", "lab", "settings"];
let currentView = "home";
// Switch the visible view (and the URL hash) and render it.
function show(view, arg) {
  currentView = view;
  document.body.classList.toggle("wide", view === "detail");
  for (const s of document.querySelectorAll(".view")) s.hidden = s.id !== "view-" + view;
  if (view === "lab" && labPane === "live") requestAnimationFrame(poseLoop);
  const tab = view === "detail" ? "history" : view;
  for (const b of document.querySelectorAll("#tabs button")) b.classList.toggle("on", b.dataset.view === tab);
  const h = "#" + view + (arg ? "/" + arg : "");
  if (location.hash !== h) history.replaceState(null, "", h);
  window.scrollTo(0, 0);
  render();
}
for (const b of document.querySelectorAll("#tabs button")) b.onclick = () => show(b.dataset.view);
$("btnSettings").onclick = () => show("settings");
$("hubBadge").onclick = () => { show("lab"); showLab("devices"); };
$("btnHomeRun").onclick = () => show("run");
$("btnBack").onclick = () => show("history");
let labPane = "devices";
// Switch Lab sub-pane; opening Live starts the pose stream and the 3D model's draw loop.
function showLab(p) {
  const was = labPane; labPane = p;
  if (p === "live" && was !== "live") { renderFlips(); renderPoseTable(); requestAnimationFrame(poseLoop); }
  setTimeout(poseKeepAlive, 0);
  for (const b of document.querySelectorAll("#labSeg button")) b.classList.toggle("on", b.dataset.lab === p);
  for (const d of document.querySelectorAll(".labpane")) d.hidden = d.id !== "lab-" + p;
}
for (const b of document.querySelectorAll("#labSeg button")) b.onclick = () => showLab(b.dataset.lab);

// ---------------------------------------------------------------- auth
$("btnLogin").onclick = async () => {
  const p = new GoogleAuthProvider();
  try { await signInWithPopup(auth, p); }
  catch (e) {
    if (String(e.code).includes("popup")) await signInWithRedirect(auth, p);
    else $("loginErr").textContent = e.message;
  }
};
$("btnLogout").onclick = () => signOut(auth);
$("btnCopyUid").onclick = () => navigator.clipboard.writeText(auth.currentUser?.uid || "");

onAuthStateChanged(auth, (user) => {
  unsubs.forEach((u) => u()); unsubs = [];
  $("tabs").hidden = !user; $("btnSettings").hidden = !user; $("hubBadge").hidden = !user;
  if (!user) { for (const s of document.querySelectorAll(".view")) s.hidden = s.id !== "view-login"; return; }
  $("userEmail").textContent = user.email;
  $("userUid").textContent = user.uid;
  const [v, arg] = (location.hash || "#home").slice(1).split("/");
  if (v === "detail" && arg) openRun(arg); else show(VIEWS.includes(v) ? v : "home");
  startListeners();
});

window.addEventListener("hashchange", () => {
  if (!auth.currentUser) return;
  const [v, arg] = (location.hash || "#home").slice(1).split("/");
  if (v === "detail" && arg) { if (arg !== detailSid || currentView !== "detail") openRun(arg); }
  else if (VIEWS.includes(v) && v !== currentView) show(v);
});

// Human-readable message for a Firebase error (most often a missing rule or a sign-in problem).
function permissionHint(err) {
  if (String(err?.code || err).includes("permission")) return "Permission denied: deploy the database rules (firebase deploy --only database).";
  return String(err?.message || err);
}

// ---------------------------------------------------------------- listeners
function startListeners() {
  unsubs.push(onValue(ref(rtdb, "live"), (s) => {
    live = s.val();
    // judge freshness on THIS phone's clock: when did a new hub write arrive? (no phone-vs-server clock skew)
    if (live?.updatedAt && live.updatedAt !== lastUpdatedAt) { lastUpdatedAt = live.updatedAt; liveArrivedAt = Date.now(); }
    onLive();
  },
    (e) => { $("netBar").textContent = permissionHint(e); }));
  unsubs.push(onValue(ref(rtdb, "control/ack"), (s) => onAck(s.val())));
  unsubs.push(onValue(ref(rtdb, "runs"), (s) => { runs = s.val() || {}; render(); },
    (e) => { $("historyList").innerHTML = `<div class="card err">${esc(permissionHint(e))}</div>`; }));
  unsubs.push(onValue(ref(rtdb, "uploads"), (s) => { uploads = s.val() || {}; if (["home", "history", "run"].includes(currentView)) render(); }, () => {}));
  unsubs.push(onValue(ref(rtdb, "pose"), (s) => { onPose(s.val()); }, () => {}));
  unsubs.push(onValue(ref(rtdb, "server"), (s) => { server = s.val(); if (currentView === "home") renderSync(); }, () => {}));
  unsubs.push(onValue(ref(rtdb, "phonemarks"), (s) => { cloudMarks = s.val() || {}; if (["home", "history"].includes(currentView)) render(); }, () => {}));
  unsubs.push(onValue(ref(rtdb, "profile/targets"), (s) => {
    if (s.val()) { targets = { ...TARGET_DEFAULTS, ...s.val() }; LS.set("strideTargets", targets); fillTargets(); render(); }
  }, () => {}));
  startStepListeners();
  const t = setInterval(() => { onLive(); }, 1000);  // timers + "seconds ago"
  unsubs.push(() => clearInterval(t));
}

// /live listener: store the latest status and its arrival time on this phone, then re-render.
function onLive() {
  renderBadge();
  poseKeepAlive();
  if (currentView === "lab") { renderNodes(); renderCalLive(); if (!calib || calib.done) renderBase(); }
  if (currentView === "home") renderHomeSensors();
  if (currentView === "run") renderRun();
}
// Re-render the current view (called on every data change).
function render() {
  renderBadge();
  if (currentView === "home") renderHome();
  else if (currentView === "run") renderRun();
  else if (currentView === "history") renderHistory();
  else if (currentView === "trends") renderTrends();
  else if (currentView === "detail") renderDetail();
  else if (currentView === "lab") { renderNodes(); renderCalLive(); renderRunAdmin(); renderBase(); }
  else if (currentView === "settings") renderSettings();
}

// ---------------------------------------------------------------- node status helpers
let lastUpdatedAt = 0, liveArrivedAt = 0;
// How long ago the hub's status arrived, measured with this phone's clock (immune to phone/hub clock skew).
function hubAgeMs() {
  if (!live?.updatedAt) return Infinity;
  // the first snapshot after opening the app can be old: trust its server time; afterwards use arrival time on this phone
  return liveArrivedAt && Math.abs(liveArrivedAt - live.updatedAt) > 120000 ? Date.now() - live.updatedAt : Date.now() - (liveArrivedAt || live.updatedAt);
}
// /live is written every 2 s (10 s while running); allow for a slow write or a Wi-Fi hiccup before calling it offline
function hubOnline() { return hubAgeMs() < (live?.hub?.state === "running" ? 40000 : 20000); }
const hubLate = () => hubOnline() && hubAgeMs() > (live?.hub?.state === "running" ? 25000 : 8000);
// A node counts as online if the hub is online and heard from it in the last few seconds.
function nodeOnline(key) {
  if (!hubOnline()) return false;
  if (key === "hub") return true;
  const n = live?.[key];
  return !!n && n.ageMs < (n.state === "running" ? 15000 : 5000);
}
const LIPO = [[3.3, 0], [3.5, 5], [3.6, 12], [3.7, 27], [3.8, 45], [3.9, 62], [4.0, 78], [4.1, 90], [4.2, 100]];
// Battery percentage from cell voltage (piecewise-linear Li-Po discharge curve).
function battPct(mv) {
  const v = (mv || 0) / 1000;
  if (v <= LIPO[0][0]) return 0;
  for (let i = 1; i < LIPO.length; i++) if (v <= LIPO[i][0]) {
    const [v0, p0] = LIPO[i - 1], [v1, p1] = LIPO[i];
    return Math.round(p0 + (p1 - p0) * (v - v0) / (v1 - v0));
  }
  return 100;
}
const ago = (ms) => ms < 60000 ? Math.round(ms / 1000) + " s" : ms < 3600000 ? Math.round(ms / 60000) + " min" : ms < 86400000 ? Math.round(ms / 3600000) + " h" : Math.round(ms / 86400000) + " d";

// Header badge: how many of the three sensors are online.
function renderBadge() {
  const b = $("hubBadge");
  if (!live || !hubOnline()) { b.textContent = "sensors offline"; b.className = "badge off"; return; }
  const n = ROLES.filter(({ key }) => nodeOnline(key)).length;
  const running = live.hub?.state === "running";
  if (hubLate()) { b.textContent = "reconnecting…"; b.className = "badge mid"; return; }
  b.textContent = running ? `recording · ${n}/3` : `${n}/3 sensors`;
  b.className = "badge " + (running ? "mid" : n === 3 ? "on" : "mid");
}

// ---------------------------------------------------------------- phone marks (work with no connection)
let phoneMarks = LS.get("stridePhoneMarks", []);
let knownSession = (() => { try { return localStorage.getItem("strideSession") || ""; } catch (e) { return ""; } })();
// Remember the current session ID (also in localStorage) so phone marks can be attached to it.
function setKnownSession(sid) { if (sid && sid !== knownSession) { knownSession = sid; try { localStorage.setItem("strideSession", sid); } catch (e) {} } }
// Record a mark on the phone clock (and in the cloud when online), so a run can be segmented with no signal.
function phoneMark(label) {
  const m = { session: knownSession || "", label, utc_ms: Date.now(), hub_online: hubOnline() };
  phoneMarks.push(m);
  LS.set("stridePhoneMarks", phoneMarks.slice(-3000));
  push(ref(rtdb, "phonemarks"), m).catch(() => {});   // best effort; the local copy is the one that matters
  renderMarkCount();
  return m;
}
// Show how many phone marks are stored on this device.
function renderMarkCount() { const el = $("markCount"); if (el) el.textContent = `${phoneMarks.length} phone marks stored`; }
// Download the phone marks as CSV (merged into the analysis by tools/calibrate.py and the pipeline).
function downloadMarks() {
  const cols = ["session", "label", "utc_ms", "hub_online"];
  const text = [cols.join(",")].concat(phoneMarks.map((m) => cols.map((c) => m[c] ?? "").join(","))).join("\n");
  stDownload(`phone_marks_${new Date().toISOString().slice(0, 10)}.csv`, text);
}
$("btnMarksCsv").onclick = downloadMarks;

// ---------------------------------------------------------------- commands
async function sendCmd(type, label = "") {
  const id = Math.floor(Date.now() / 100) % 4000000000;
  pendingCmds.set(id, { type, label, at: Date.now() });
  logCmd(`→ ${type}${label ? " " + label : ""} sent`);
  await set(ref(rtdb, "control/cmd"), { id, type, label, ts: Date.now() });
  setTimeout(() => { if (pendingCmds.has(id)) { logCmd(`✗ ${type}: no reply from the hub in 10 s`); pendingCmds.delete(id); } }, 10000);
  return id;
}
// /control/ack listener: show which nodes acknowledged the last command.
function onAck(a) {
  if (!a) return;
  const p = pendingCmds.get(a.id);
  if (!p && a.id !== 0) return;
  pendingCmds.delete(a.id);
  if (a.session) setKnownSession(a.session);
  if (p?.type === "new_session" && a.session) { const r = LS.get("strideActiveRun", null); if (r && !r.t0) { r.sid = a.session; LS.set("strideActiveRun", r); } }
  const parts = ROLES.map(({ key, name }) => `${name} ${a[key] ? "✓" : "✗"}`).join(" · ");
  logCmd(`${a.id === 0 ? "auto-stop" : p.type}${a.session ? " (" + a.session + ")" : ""}: ${parts}`);
  if (currentView === "run") renderRun();
}
// Append a line to the Lab command log.
function logCmd(t) {
  const d = document.createElement("div");
  d.textContent = new Date().toLocaleTimeString() + "  " + t;
  $("cmdLog").prepend(d);
}
for (const b of document.querySelectorAll("[data-cmd]")) {
  b.onclick = () => {
    const c = b.dataset.cmd;
    if (c === "calibrate") { doCalibrate(); return; }
    if (c === "stop" && !confirm("Stop and close this session?")) return;
    if (c === "start") phoneMark("run_start");
    if (c === "stop") phoneMark("run_stop");
    if ((c === "start" || c === "stop") && !hubOnline()) logCmd(`${c}: hub not connected. Time stamped on this phone; the command is sent when the hub reconnects.`);
    sendCmd(c);
  };
}

// ---------------------------------------------------------------- lab: node cards
const yes = (b) => (b ? '<b class="ok">✓</b>' : '<b class="bad">✗</b>');
// Lab > Devices: one card per node with state, battery, storage, sensor checks, link quality and diagnostics.
function renderNodes() {
  const on = hubOnline();
  const net = live?.net;
  $("netBar").textContent = !live ? "Waiting for the hub…" :
    `${on ? "Hub online" : "Hub last seen " + ago(hubAgeMs()) + " ago"} · ${net?.ssid || "no Wi-Fi"}${net?.hotspot ? " (hotspot)" : ""} · ` +
    `Wi-Fi ${net?.wifiRssi ?? "–"} dBm · ESP-NOW ch ${net?.channel ?? "–"} · time ${net?.timeOk ? "NTP" : "not synced"} · cloud ${net?.latencyMs ?? "–"} ms` +
    (net?.uptimeS !== undefined ? ` · hub up ${ago(net.uptimeS * 1000)} (last reset: ${["?", "power-on", "external", "software", "CRASH", "int. watchdog", "task watchdog", "watchdog", "sleep", "BROWNOUT", "SDIO", "USB", "JTAG"][net.resetReason] || "?"}) · status gap ${((net.liveGapMs || 0) / 1000).toFixed(1)} s` : "");
  $("nodeCards").innerHTML = ROLES.map(({ key, name, bytesPerS, img }) => {
    const n = live?.[key];
    const online = nodeOnline(key);
    if (!n) return `<div class="card node"><h2>${name}<span class="badge off">no data</span></h2>
      <p class="muted small">${key === "hub" ? "Switch the hub on near known Wi-Fi." : "Not heard by the hub yet."}</p></div>`;
    const usedPct = n.flashTotalKb ? 100 * (1 - n.flashFreeKb / n.flashTotalKb) : 0;
    const minsLeft = Math.floor((n.flashFreeKb * 1024) / bytesPerS / 60);
    const v = n.battMv / 1000;
    const battCls = v > 3.7 ? "ok" : v > 3.5 ? "mid" : "bad";
    return `<div class="card node">
      <h2><span class="row"><img class="devimg" src="${img}" alt="">${name}</span><span class="badge ${online ? (n.state === "running" ? "mid" : "on") : "off"}">${online ? esc(n.state) : "offline"}</span></h2>
      <div class="kv">
        <span>Battery</span><span class="${battCls}">${v ? v.toFixed(2) + " V · " + battPct(n.battMv) + " %" : "–"}</span>
        <span>Flash</span><span>${(n.flashFreeKb / 1024).toFixed(1)} MB free · ~${minsLeft} min${n.flashFull ? ' <b class="bad">FULL</b>' : ""}</span>
        <span>IMU</span><span>${yes(n.imuOk)} peak ${(n.amaxMg / 1000).toFixed(1)} g · ${n.gmaxDps}°/s</span>
        ${n.hasFsr ? `<span>FSR</span><span>${n.fsrMin ?? "?"}–${n.fsrRaw} (thr ${n.thrOn ?? "?"}/${n.thrOff ?? "?"}) ${n.contact ? '<b class="ok">contact</b>' : '<span class="muted">air</span>'} · ${n.contacts} steps</span>` : ""}
        ${n.hasMag ? `<span>Magnet</span><span>${yes(n.magOk)} |B| ${n.bmagUt} µT</span>` : ""}
        ${key !== "hub" ? `<span>Link</span><span>${n.rssi} dBm · ${n.beaconsRx} beacons · ${Math.round(n.ageMs / 100) / 10} s ago</span>` : ""}
        <span>Base</span><span>${n.tilt >= 0 ? `tilt ${n.tilt.toFixed(1)}° · ${n.calAgeMin >= 65534 ? "stored" : n.calAgeMin + " min ago"}` : n.calState === 1 ? "measuring…" : "not calibrated"}</span>
        <span>To sync</span><span>${n.pending ?? 0} session(s)</span>
        <span>Session</span><span>${esc(n.session || "–")}${n.samples ? " · " + n.samples + " samples" : ""}${n.drops ? ' · <b class="bad">' + n.drops + " drops</b>" : ""}</span>
      </div>
      <div class="bar"><i style="width:${usedPct.toFixed(0)}%"></i></div>
    </div>`;
  }).join("");
  const sid = live?.hub?.session;
  if (sid) setKnownSession(sid);
  $("sessionLine").textContent = sid ? `Open session ${sid} (${live.hub.state})` : "No session open.";
  const st = live?.hub?.state;
  for (const b of document.querySelectorAll("[data-cmd]")) {
    const c = b.dataset.cmd;
    b.disabled = (c === "new_session" && (!on || st === "running")) || (c === "upload" && (!on || !!sid));
  }
}

// ---------------------------------------------------------------- live steps + step-detection tests
// Each FSR initial contact on a shin is sent to the hub (ESP-NOW) and written to /stepstream/<utcMs>_<role>_<seq>.
// Latency chain: contact -> shin send (lagMs) -> hub receive (rxUtc) -> Firebase server (srv) -> this phone (arrival).
const STEP_TESTS = [
  { id: "still", name: "Stand still, 30 s", secs: 30, target: 0, hint: "Stand still, normal posture, small natural sway. Every detected step is a false positive." },
  { id: "shift", name: "Weight shifts, 30 s", secs: 30, target: 0, hint: "Feet planted, rock your weight left-right and heel-toe. Heels never leave the floor, so every detected step is a false positive." },
  { id: "walk", name: "Walk 20 steps per foot", secs: 0, target: 20, hint: "Walk normally and count 40 steps (20 per foot). Turn as needed. Then press Stop." },
  { id: "slow", name: "Slow walk 20 per foot", secs: 0, target: 20, hint: "Very slow, short steps (hardest case for the threshold). Count 40 steps." },
  { id: "jog", name: "Jog on the spot, 30 s", secs: 30, target: null, hint: "Film at 240 fps or count steps aloud; enter the true counts after." },
  { id: "run", name: "Run on the spot fast, 20 s", secs: 20, target: null, hint: "High cadence, light contacts. Film and count after." },
  { id: "stairs", name: "Stairs up and down", secs: 0, target: null, hint: "One flight up and down. Count steps per foot." },
];
let stepRows = [];             // every step received since the page opened
let stepTest = null;           // { def, t0, t1, rows, timer }
let stepTests = {};            // saved results from /steptests
let lastStepRender = 0;

// Listen to new step events only (startAfter the newest key) so old history is not downloaded.
function startStepListeners() {
  const q = rquery(ref(rtdb, "stepstream"), orderByKey(), startAfter(String(Date.now() - 3000).padStart(13, "0")));
  unsubs.push(onChildAdded(q, (snap) => onStep(snap.val(), Date.now()),
    (e) => { $("stepNote").textContent = permissionHint(e); }));
  unsubs.push(onValue(ref(rtdb, "steptests"), (s) => { stepTests = s.val() || {}; renderStepTests(); }));
}

// One live step event: update per-leg counters, cadence and contact time, and any running step test.
function onStep(r, arrival) {
  if (!r || !r.leg) return;
  r.arrival = arrival;
  if (r.icUtc > 0) {
    r.latMs = arrival - r.icUtc;                       // contact -> on this phone
    r.radioMs = r.rxUtc - r.icUtc - r.lagMs;           // air + hub queue (hub clock)
    r.cloudMs = typeof r.srv === "number" ? r.srv - r.rxUtc : null;   // hub -> Firebase (NTP vs Google clock)
    r.pushMs = typeof r.srv === "number" ? arrival - r.srv : null;    // Firebase -> phone (phone clock vs Google clock)
  }
  stepRows.push(r);
  if (stepRows.length > 5000) stepRows.splice(0, 1000);
  if (stepTest && !stepTest.t1) stepTest.rows.push(r);
  const f = $("foot" + r.leg);
  if (f) { f.classList.remove("hit"); void f.offsetWidth; f.classList.add("hit"); }
  if (arrival - lastStepRender > 150) { lastStepRender = arrival; renderLiveSteps(); if (currentView === "run") renderRunLive(); }
}

const stMed = (a) => { const b = a.filter((x) => Number.isFinite(x)).sort((x, y) => x - y); return b.length ? b[Math.floor(b.length / 2)] : null; };
const stPct = (a, p) => { const b = a.filter((x) => Number.isFinite(x)).sort((x, y) => x - y); return b.length ? b[Math.min(b.length - 1, Math.floor(p * b.length))] : null; };
const stFmt = (x, d = 0) => (x === null || x === undefined || !Number.isFinite(x) ? "–" : x.toFixed(d));

// Per-leg live statistics (steps, cadence, stance, delays) from the recent step events.
function legStats(rows, leg) {
  const R = rows.filter((r) => r.leg === leg);
  let gaps = 0;
  for (let i = 1; i < R.length; i++) { const g = R[i].seq - R[i - 1].seq - 1; if (g > 0 && g < 50) gaps += g; }
  const strides = R.map((r) => r.strideMs).filter((x) => x > 250 && x < 3000);
  const stances = R.map((r) => r.stanceMs).filter((x) => x > 50 && x < 2000);
  const ms = stMed(strides);
  return {
    n: R.length, lost: gaps, lossPct: R.length + gaps ? (100 * gaps) / (R.length + gaps) : 0,
    cadence: ms ? 120000 / ms : null, strideMs: ms, stanceMs: stMed(stances),
    peak: stMed(R.map((r) => r.peak)), thrOn: R.length ? R[R.length - 1].thrOn : null, thrOff: R.length ? R[R.length - 1].thrOff : null,
    latMed: stMed(R.map((r) => r.latMs)), latP95: stPct(R.map((r) => r.latMs), 0.95),
    lagMed: stMed(R.map((r) => r.lagMs)), radioMed: stMed(R.map((r) => r.radioMs)), cloudMed: stMed(R.map((r) => r.cloudMs)), pushMed: stMed(R.map((r) => r.pushMs)),
    rssi: stMed(R.map((r) => r.rssi)), lastAt: R.length ? R[R.length - 1].arrival : null,
  };
}

// Lab > Steps: live per-leg step counts and timing.
function renderLiveSteps() {
  const rows = stepTest && !stepTest.t1 ? stepTest.rows : stepRows.slice(-60);
  for (const leg of ["L", "R"]) {
    const s = legStats(rows, leg);
    $("count" + leg).textContent = stepTest && !stepTest.t1 ? s.n : legStats(stepRows, leg).n;
    $("stats" + leg).innerHTML =
      `cadence <b>${stFmt(s.cadence)}</b> spm · stance <b>${stFmt(s.stanceMs)}</b> ms<br>` +
      `peak ${stFmt(s.peak)} · thr ${stFmt(s.thrOn)}/${stFmt(s.thrOff)}<br>` +
      `latency ${stFmt(s.latMed)} ms (p95 ${stFmt(s.latP95)}) · lost ${s.lost} (${stFmt(s.lossPct, 1)}%)`;
  }
  const all = legStats(rows, "L"), allR = legStats(rows, "R");
  const lagParts = [["shin detect→send", all.lagMed, allR.lagMed], ["radio + hub", all.radioMed, allR.radioMed],
    ["hub → Firebase", all.cloudMed, allR.cloudMed], ["Firebase → phone", all.pushMed, allR.pushMed]];
  $("stepLatency").innerHTML = "<tr><th>Latency stage (median ms)</th><th>L</th><th>R</th></tr>" +
    lagParts.map(([n, l, r]) => `<tr><td>${n}</td><td>${stFmt(l)}</td><td>${stFmt(r)}</td></tr>`).join("");
}

// Lab > Steps: choose a test (stand, weight shifts, walk, jog...) with its expected true step counts.
function renderStepTestPicker() {
  $("stepTestSel").innerHTML = STEP_TESTS.map((t) => `<option value="${t.id}">${t.name}</option>`).join("");
  const upd = () => { const d = STEP_TESTS.find((t) => t.id === $("stepTestSel").value); $("stepTestHint").textContent = d.hint; };
  $("stepTestSel").onchange = upd; upd();
}
renderStepTestPicker();

$("btnStepStart").onclick = async () => {
  if (stepTest && !stepTest.t1) return;
  const def = STEP_TESTS.find((t) => t.id === $("stepTestSel").value);
  stepTest = { def, t0: Date.now(), t1: null, rows: [] };
  $("stepResult").hidden = true;
  $("btnStepStart").disabled = true; $("btnStepStop").disabled = false;
  if (live?.hub?.session) sendCmd("mark", `st_${def.id}_start`);   // also marked in the flash logs
  let left = def.secs;
  const tick = () => {
    const el = (Date.now() - stepTest.t0) / 1000;
    $("stepTimer").textContent = def.secs ? `${Math.max(0, def.secs - el).toFixed(0)} s left` : `${el.toFixed(0)} s`;
    if (def.secs && el >= def.secs) stopStepTest();
  };
  stepTest.timer = setInterval(tick, 250); tick();
  renderLiveSteps();
};
$("btnStepStop").onclick = () => stopStepTest();

// Finish a step test, compute detected vs true steps and delays, and save it to /steptests.
function stopStepTest() {
  if (!stepTest || stepTest.t1) return;
  // keep steps that were already in flight (latency < 2 s) when Stop was pressed
  stepTest.t1 = Date.now();
  clearInterval(stepTest.timer);
  $("btnStepStart").disabled = false; $("btnStepStop").disabled = true;
  if (live?.hub?.session) sendCmd("mark", `st_${stepTest.def.id}_end`);
  setTimeout(() => {
    const L = legStats(stepTest.rows, "L"), R = legStats(stepTest.rows, "R");
    $("detL").textContent = L.n; $("detR").textContent = R.n;
    $("trueL").value = stepTest.def.target ?? ""; $("trueR").value = stepTest.def.target ?? "";
    $("stepResult").hidden = false;
    $("stepTimer").textContent = `done (${((stepTest.t1 - stepTest.t0) / 1000).toFixed(0)} s)`;
    renderLiveSteps();
  }, 2000);
}

$("btnStepSave").onclick = async () => {
  if (!stepTest?.t1) return;
  const L = legStats(stepTest.rows, "L"), R = legStats(stepTest.rows, "R");
  const tl = $("trueL").value === "" ? null : Number($("trueL").value);
  const tr = $("trueR").value === "" ? null : Number($("trueR").value);
  const all = stepTest.rows.map((r) => r.latMs);
  const rec = {
    test: stepTest.def.id, name: stepTest.def.name, t0: stepTest.t0, t1: stepTest.t1, session: live?.hub?.session || "",
    trueL: tl, trueR: tr, detL: L.n, detR: R.n, lostL: L.lost, lostR: R.lost,
    cadL: L.cadence, cadR: R.cadence, stanceL: L.stanceMs, stanceR: R.stanceMs,
    latMed: stMed(all), latP95: stPct(all, 0.95), lagMed: stMed(stepTest.rows.map((r) => r.lagMs)),
    radioMed: stMed(stepTest.rows.map((r) => r.radioMs)), cloudMed: stMed(stepTest.rows.map((r) => r.cloudMs)),
    pushMed: stMed(stepTest.rows.map((r) => r.pushMs)), thrOnL: L.thrOn, thrOnR: R.thrOn, note: $("stepNoteIn").value || "",
  };
  for (const k of Object.keys(rec)) if (rec[k] === null || Number.isNaN(rec[k])) delete rec[k];
  await push(ref(rtdb, "steptests"), rec);
  stepTest.saved = true;
  $("stepResult").hidden = true;
  $("stepNoteIn").value = "";
};

$("btnStepCsvRaw").onclick = () => {
  const rows = stepTest?.rows?.length ? stepTest.rows : stepRows;
  const cols = ["leg", "seq", "icUtc", "rxUtc", "srv", "arrival", "lagMs", "radioMs", "cloudMs", "pushMs", "latMs", "stanceMs", "strideMs", "peak", "thrOn", "thrOff", "contacts", "rssi"];
  stDownload(`steps_raw_${stepTest?.def?.id || "live"}_${new Date().toISOString().slice(0, 19).replace(/:/g, "")}.csv`,
    [cols.join(",")].concat(rows.map((r) => cols.map((c) => r[c] ?? "").join(","))).join("\n"));
};
$("btnStepCsvTests").onclick = () => {
  const cols = ["test", "name", "t0", "t1", "session", "trueL", "trueR", "detL", "detR", "lostL", "lostR", "cadL", "cadR", "stanceL", "stanceR",
    "latMed", "latP95", "lagMed", "radioMed", "cloudMed", "pushMed", "thrOnL", "thrOnR", "note"];
  const rows = Object.values(stepTests).sort((a, b) => a.t0 - b.t0);
  stDownload("step_tests.csv", [cols.join(",")].concat(rows.map((r) => cols.map((c) => JSON.stringify(r[c] ?? "")).join(","))).join("\n"));
};
$("btnStepClear").onclick = async () => {
  if (!confirm("Delete the raw step stream stored in Firebase? Saved test results are kept.")) return;
  await remove(ref(rtdb, "stepstream"));
  stepRows = []; renderLiveSteps();
};

// Download text as a file (CSV exports).
function stDownload(name, text) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/csv" }));
  a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

// Saved step tests as cards (mobile-friendly) with detection rate, false steps and delay statistics.
function renderStepTests() {
  const rows = Object.values(stepTests).sort((a, b) => b.t0 - a.t0);
  if (!rows.length) { $("stepTests").innerHTML = '<p class="muted">No saved tests yet.</p>'; return; }
  let sumTrue = 0, sumHit = 0, fp = 0;
  const err = (d, t) => (t === undefined || t === null ? "–" : t === 0 ? (d === 0 ? "0" : `+${d} FP`) : `${(100 * (d - t) / t).toFixed(1)}%`);
  const body = rows.map((r) => {
    for (const [d, t] of [[r.detL, r.trueL], [r.detR, r.trueR]]) {
      if (t === undefined || t === null) continue;
      if (t === 0) fp += d; else { sumTrue += t; sumHit += Math.min(d, t); fp += Math.max(0, d - t); }
    }
    return `<div class="testcard"><div class="top"><b>${esc(r.name)}</b><span class="muted">${new Date(r.t0).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span></div>
      ${r.note ? `<div class="muted">${esc(r.note)}</div>` : ""}
      <div class="grid3">
        <div><span>true L/R</span><b>${r.trueL ?? "?"} / ${r.trueR ?? "?"}</b></div>
        <div><span>detected L/R</span><b>${r.detL} / ${r.detR}</b></div>
        <div><span>error L / R</span><b>${err(r.detL, r.trueL)} / ${err(r.detR, r.trueR)}</b></div>
        <div><span>cadence L/R</span><b>${stFmt(r.cadL)} / ${stFmt(r.cadR)}</b></div>
        <div><span>latency med (p95)</span><b>${stFmt(r.latMed)} (${stFmt(r.latP95)}) ms</b></div>
        <div><span>lost packets</span><b>${(r.lostL ?? 0) + (r.lostR ?? 0)}</b></div>
      </div></div>`;
  }).join("");
  $("stepTests").innerHTML =
    `<div class="stats"><div class="stat"><div class="v">${sumTrue ? (100 * sumHit / sumTrue).toFixed(1) : "–"}<small>%</small></div><div class="k">detected of ${sumTrue} true steps</div></div>
     <div class="stat"><div class="v">${fp}</div><div class="k">extra detections</div></div><div class="stat"><div class="v">${rows.length}</div><div class="k">tests saved</div></div></div>${body}`;
}

// ---------------------------------------------------------------- calibration
// Each step sends marks cal_<id>_start / cal_<id>_end (ids <= 13 chars: labels are 24 bytes).
// tools/calibrate.py finds every segment by these labels.
const any = () => true;
const allStill = (L) => ROLES.every(({ key }) => !L[key] || (L[key].gmaxDps ?? 999) < 15);
const PROTOCOLS = {
  strapped: {
    name: "Strapped (before every run)",
    intro: "Do these after <b>New session</b>, with all three nodes strapped on. Each step is marked in every node's log.",
    steps: [
      { id: "still", title: "Stand still", secs: 10, how: "Feet hip-width apart, arms relaxed, look ahead. Gyro bias + gravity direction (sensor-to-segment alignment) for every node.",
        check: (L) => ROLES.every(({ key }) => (L[key]?.gmaxDps ?? 999) < 30), checkText: "all nodes below 30°/s" },
      { id: "feet_together", title: "Feet together", secs: 5, how: "Inner ankles touching. Magnet reference at minimum step width.",
        check: (L) => (L.shinR?.bmagUt ?? 0) > 0, checkText: "|B| recorded on the right shin" },
      { id: "feet_30cm", title: "Feet 30 cm apart", secs: 5, how: "Insides of the feet on tape marks 30 cm apart. Second magnet reference.",
        check: (L) => (L.shinR?.bmagUt ?? 0) > 0, checkText: "|B| recorded (should be lower than feet together)" },
      { id: "lift_left", title: "Lift left foot", secs: 5, how: "Stand on the right foot, left foot off the floor.",
        check: (L) => L.shinL && L.shinR && !L.shinL.contact && L.shinR.contact, checkText: "left FSR off, right FSR on" },
      { id: "lift_right", title: "Lift right foot", secs: 5, how: "Stand on the left foot, right foot off the floor.",
        check: (L) => L.shinL && L.shinR && L.shinL.contact && !L.shinR.contact, checkText: "right FSR off, left FSR on" },
      { id: "hops", title: "3 hops", secs: 6, how: "Three two-footed hops in place. Impact spikes on all three nodes give a sync check.",
        check: (L) => ROLES.every(({ key }) => (L[key]?.amaxMg ?? 0) > 2500), checkText: "all nodes saw > 2.5 g" },
    ],
  },
  body: {
    name: "Body check: FSR + IMUs + magnet (strapped, shoes on)",
    intro: "All three nodes strapped on, shoes laced as for running. <b>New session</b> first. Checks every sensor in the body configuration: FSR preload and unloading per foot, where each FSR sits (heel or forefoot), magnet |B| at known ankle gaps, shank swing direction, and a counted march.",
    steps: [
      { id: "body_stand", title: "Stand still, both feet", secs: 10, how: "Feet hip-width, weight even, look ahead. FSR preload baseline + gravity direction (mounting alignment) for every node.", check: allStill, checkText: "all nodes still" },
      { id: "body_lift_l", title: "Lift left foot", secs: 6, how: "Stand on the right foot, left foot clear of the floor. Left FSR should DROP to its swing level.", check: (L) => L.shinL && !L.shinL.contact, checkText: "left shows air" },
      { id: "body_lift_r", title: "Lift right foot", secs: 6, how: "Stand on the left foot, right foot clear. Right FSR should drop.", check: (L) => L.shinR && !L.shinR.contact, checkText: "right shows air" },
      { id: "body_toes", title: "Up on toes", secs: 5, how: "Both heels off the floor, weight on forefoot. A heel-placed FSR drops; a forefoot one rises.", check: any, checkText: "logged" },
      { id: "body_heels", title: "Back on heels", secs: 5, how: "Toes lifted, weight on heels. The opposite of the last step.", check: any, checkText: "logged" },
      ...[0, 10, 20, 30].map((d) => ({ id: "body_ft" + d, title: d ? `Inner ankles ${d} cm apart` : "Inner ankles touching", secs: 5,
        how: d ? `Ruler on the floor: inner ankle bones ${d} cm apart, feet parallel. Magnet |B| at a known gap, in the worn position.` : "Feet together, inner ankles touching. Smallest gap.",
        check: (L) => (L.shinR?.bmagUt ?? 0) > 0, checkText: "|B| live on the right shin" })),
      { id: "body_swing_l", title: "Left leg swings", secs: 8, how: "Stand on the right leg, hold something; swing the left leg forward and back 5 times. Fixes the shank's swing axis and sign.", check: any, checkText: "logged" },
      { id: "body_swing_r", title: "Right leg swings", secs: 8, how: "Stand on the left leg; swing the right leg forward and back 5 times.", check: any, checkText: "logged" },
      { id: "body_hops", title: "3 hops", secs: 6, how: "Three two-footed hops in place. Shared impacts on all three nodes = time-sync check on the body.", check: (L) => ROLES.every(({ key }) => (L[key]?.amaxMg ?? 0) > 2500), checkText: "all nodes saw > 2.5 g" },
      { id: "body_march", title: "March: 10 steps per foot", secs: 15, how: "March on the spot and count exactly 10 lifts of each foot. FSR detection check with a known count.", check: any, checkText: "logged" },
    ],
  },
  imu: {
    name: "Bench A: IMUs (all nodes taped to one box)",
    intro: "Tape all three nodes firmly to one rigid box (a shoebox or a thick book) so they move as one. <b>New session</b> first. " +
      "Faces 1–6: put the box down on each of its six faces in turn on a flat table (any order, each face once). Don't touch it while counting.",
    steps: [
      { id: "b_still", title: "Still, 30 s", secs: 30, how: "Box flat on the table, nobody touching the table. Gyro bias, accel/gyro noise, Allan-style stability.", check: allStill, checkText: "all nodes < 15°/s" },
      ...[1, 2, 3, 4, 5, 6].map((k) => ({ id: "b_face" + k, title: `Face ${k} down`, secs: 8,
        how: `Box resting on face ${k}. 6-position accelerometer calibration: each axis sees +1 g and −1 g once.`, check: allStill, checkText: "still" })),
      ...[0, 10, 20, 30, 45].map((d) => ({ id: "b_tilt" + d, title: `Tilt ${d}°`, secs: 8,
        how: d === 0 ? "Box flat on a board (a big book). This is the 0° reference." :
          `Raise one end of the board until the iPhone Measure app (Level) on the board reads ${d}°. Static tilt-angle accuracy.`,
        check: allStill, checkText: "still" })),
      { id: "b_turn", title: "4 × 90° turns", secs: 20, how: "Box flat, one edge against a straight edge (book/wall). Rotate 90° on the table, re-seat against the edge, four times = 360°. Gyro scale check (integrated angle vs 360°).",
        check: any, checkText: "logged" },
      { id: "b_taps", title: "20 sharp taps", secs: 30, how: "Lift the box ~2 cm and drop it, or rap it hard with a knuckle, ~1 per second. Every impact is seen by all three IMUs at the same instant → inter-node time-sync error.",
        check: (L) => ROLES.every(({ key }) => !L[key] || (L[key].amaxMg ?? 0) > 1500), checkText: "all nodes saw > 1.5 g" },
    ],
  },
  mag: {
    name: "Bench B: magnet (right shin + magnet + ruler)",
    intro: "<b>New session</b> first. Right shin node flat on the table with a ruler running sideways from it, along the axis the left shin will sit on when running. " +
      "Distances are from the magnetometer chip to the magnet's centre. Keep the magnet's orientation the same as on the strap.",
    steps: [
      { id: "m_far", title: "Magnet away (>1.5 m)", secs: 10, how: "Magnet in another room or >1.5 m away. Earth-field baseline.", check: any, checkText: "logged" },
      { id: "m_rotate", title: "Rotate node, magnet away", secs: 40, how: "Pick up the right shin node and slowly rotate it through every orientation (figure-8s, all faces up). Hard/soft-iron calibration.", check: any, checkText: "logged" },
      ...[4, 6, 8, 10, 12, 15, 18, 22, 26, 30, 35, 40].map((d) => ({ id: "m_d" + d, title: `Magnet at ${d} cm`, secs: 6,
        how: `Magnet centre ${d} cm from the chip along the ruler. |B| vs distance → dipole fit → step-width model.`, check: (L) => (L.shinR?.bmagUt ?? 0) > 0, checkText: "|B| live" })),
      ...[-20, 20].map((a) => ({ id: "m_ang" + (a < 0 ? "m" : "p") + Math.abs(a), title: `15 cm, magnet turned ${a}°`, secs: 6,
        how: `Magnet at 15 cm but rotated ${a}° about the vertical. Orientation sensitivity (shin rotation during stance).`, check: any, checkText: "logged" })),
      { id: "m_axial", title: "15 cm, 5 cm forward", secs: 6, how: "Magnet at 15 cm sideways but 5 cm further forward along the shin. Fore-aft offset sensitivity (legs pass each other while running).", check: any, checkText: "logged" },
    ],
  },
  video: {
    name: "Video: contact timing (strapped, filmed at 240 fps)",
    intro: "All nodes strapped on, <b>New session</b> first. iPhone on the floor 2–3 m to the side, Slo-mo 240 fps, both feet in frame, well lit. " +
      "Start filming before step 1 and stop after the last step: one clip.",
    steps: [
      { id: "v_stomp1", title: "3 stomps (sync)", secs: 6, how: "Three hard flat-footed stomps with the right foot. Sharp in the video and the IMU → aligns video time to sensor time.", check: any, checkText: "logged" },
      { id: "v_walk", title: "Walk on the spot", secs: 20, how: "Walk on the spot, normal height. FSR contact on/off vs video frames.", check: any, checkText: "logged" },
      { id: "v_jog", title: "Jog on the spot", secs: 20, how: "Jog on the spot. Faster contacts, shorter stance.", check: any, checkText: "logged" },
      { id: "v_run", title: "Run past camera", secs: 30, how: "Run back and forth through the frame (5 m each way). Real heel/forefoot strikes for FSR-vs-video and IMU-vs-video contact error.", check: any, checkText: "logged" },
      { id: "v_stomp2", title: "3 stomps (sync)", secs: 6, how: "Three hard stomps again. Two sync points → also checks video vs sensor clock drift.", check: any, checkText: "logged" },
    ],
  },
};
let protocol = "strapped";
let calRunning = false;

// Calibration protocols: live sensor values per node (FSR, peak acceleration, |B|) to check each step.
function renderCalLive() {
  const L = live || {};
  $("calLive").innerHTML = ROLES.map(({ key, name }) => {
    const n = L[key];
    if (!n) return `<div><b>${name}</b><br><span class="muted">no data</span></div>`;
    return `<div><b>${name}</b><br>${(n.amaxMg / 1000).toFixed(1)} g · ${n.gmaxDps}°/s` +
      (n.hasFsr ? `<br>FSR ${n.fsrMin ?? "?"}–${n.fsrRaw} ${n.contact ? "●" : "○"}` : "") + (n.hasMag ? `<br>|B| ${n.bmagUt} µT` : "") + `</div>`;
  }).join("");
}

// Calibration protocols: the steps of the chosen protocol with their buttons.
function renderCalSteps() {
  const P = PROTOCOLS[protocol];
  $("calIntro").innerHTML = P.intro;
  $("calSteps").innerHTML = P.steps.map((s, i) => `
    <div class="card step" id="step-${s.id}">
      <div><h2>${i + 1}. ${s.title}</h2><p class="muted small">${s.how}</p></div>
      <div class="row"><span class="count" id="cnt-${s.id}"></span><button data-step="${s.id}">Run (${s.secs} s)</button></div>
      <div class="check" id="chk-${s.id}"><span class="muted">Check: ${s.checkText}</span></div>
    </div>`).join("");
  for (const b of document.querySelectorAll("[data-step]")) b.onclick = () => runStep(P.steps.find((s) => s.id === b.dataset.step));
}
$("calProtocol").innerHTML = Object.entries(PROTOCOLS).map(([k, p]) => `<option value="${k}">${p.name}</option>`).join("");
$("calProtocol").onchange = (e) => { if (!calRunning) { protocol = e.target.value; renderCalSteps(); } else e.target.value = protocol; };

// Run one protocol step: send start/end marks to the nodes and stamp them on the phone clock as a backup.
async function runStep(s) {
  if (calRunning) return;
  if (!live?.hub?.session && !knownSession && !confirm("No session seen yet. Record this step on the phone's clock anyway?")) return;
  calRunning = true;
  const cnt = $("cnt-" + s.id), chk = $("chk-" + s.id);
  for (let k = 3; k > 0; k--) { cnt.textContent = k; await sleep(1000); }   // get ready
  phoneMark(`cal_${s.id}_start`);
  if (hubOnline()) sendCmd("mark", `cal_${s.id}_start`);
  let passed = false;
  for (let k = s.secs; k > 0; k--) {
    cnt.textContent = k;
    await sleep(1000);
    if (live && s.check(live)) passed = true;
  }
  phoneMark(`cal_${s.id}_end`);
  if (hubOnline()) sendCmd("mark", `cal_${s.id}_end`);
  try { navigator.vibrate?.(200); } catch (e) { /* iOS has no vibrate */ }
  cnt.textContent = passed ? "✓" : "–";
  chk.innerHTML = passed ? `<span class="ok">Done: ${s.checkText}</span>`
    : `<span class="mid">Not confirmed live (${s.checkText}). Time-stamped on this phone; the data decides.</span>`;
  $("step-" + s.id).classList.add("done");
  calRunning = false;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));


// ==================================================================== SYNC + CALIBRATION
const serverOnline = () => !!server?.at && Date.now() - server.at < 60000;
// Sessions with upload or analysis activity, newest first.
function syncSessions() {
  // sessions that are uploading or waiting for analysis (not yet turned into a run report)
  return Object.entries(uploads || {}).filter(([sid, u]) => u && typeof u === "object" && !runs[sid] &&
    !["no_run"].includes(u.processed?.state) && ROLES.some(({ key }) => u[key] && typeof u[key] === "object"))
    .map(([sid, u]) => ({ sid, u })).sort((a, b) => (a.sid < b.sid ? 1 : -1));
}
// One line describing a session's upload/analysis progress.
function syncLine(sid, u) {
  const parts = ROLES.filter(({ key }) => u[key] || u.expected?.[key]).map(({ key, short }) => {
    const r = u[key];
    const t = !r ? "waiting" : r.done || r.state === "done" ? "✓" : r.state === "failed" ? "failed" : `${r.pct ?? 0}%`;
    return `${short} ${t}`;
  }).join(" · ");
  const p = u.processed?.state;
  const exp = ROLES.filter(({ key }) => u.expected?.[key] || u[key]).map(({ key }) => key);
  const allUp = exp.length && exp.every((k) => u[k]?.done || u[k]?.state === "done");
  const pt = !p ? (!allUp ? "uploading" : "queued for analysis") : { downloading: "downloading…", analysing: "analysing…",
    done: "report ready", error: "analysis failed: " + (u.processed.error || ""), no_run: "no running in this session" }[p] || p;
  return `<div class="metric"><div class="top"><span>${esc(sid)}</span><span class="pill ${p === "error" ? "high" : p === "done" ? "good" : "watch"}">${esc(pt)}</span></div><div class="lr">${parts}</div></div>`;
}
// Home sync card: sessions uploading or being analysed.
function renderSync() {
  const el = $("homeSync"); if (!el) return;
  const list = syncSessions();
  const waiting = ROLES.reduce((a, { key }) => a + (live?.[key]?.pending || 0), 0);
  if (!list.length && !waiting) { el.innerHTML = ""; return; }
  const canSync = hubOnline() && live?.hub?.state !== "running" && !live?.hub?.session;
  el.innerHTML = `<div class="card"><h2 class="flex">Syncing <span class="pill good">${serverOnline() ? "laptop analysis" : "cloud analysis"}</span></h2>
    ${waiting ? `<p class="small muted">${waiting} session${waiting > 1 ? "s" : ""} still on the sensors. They upload by themselves on home Wi-Fi.</p>` : ""}
    ${list.slice(0, 4).map(({ sid, u }) => syncLine(sid, u)).join("")}
    ${waiting ? `<button id="btnSyncNow" ${canSync ? "" : "disabled"}>Sync now</button>` : ""}</div>`;
  if ($("btnSyncNow")) $("btnSyncNow").onclick = () => sendCmd("upload");
}

// Base-position calibration: every node averages gravity + gyro over 4 s of standing still and keeps it (NVS).
// Live tilt is then reported relative to that base. Marks also go into the session log for the analysis.
let calib = null;    // { t0, left, done, results }
// Calibrate: countdown, phone marks, then the calibrate command; shows each node's result (ok / moved).
async function doCalibrate(after) {
  if (calib && !calib.done) return;
  calib = { t0: Date.now(), left: 3, done: false };
  const tick = () => { if (currentView === "run") renderRun(); if (currentView === "lab") renderBase(); };
  for (let k = 3; k > 0; k--) { calib.left = k; calib.phase = "ready"; tick(); await sleep(1000); }
  calib.phase = "still"; phoneMark("cal_still_start");
  if (hubOnline()) sendCmd("calibrate");
  for (let k = 5; k > 0; k--) { calib.left = k; tick(); await sleep(1000); }
  phoneMark("cal_still_end");
  calib.phase = "check"; tick();
  await sleep(4000);                                           // wait for the nodes' next status
  calib.done = true; calib.at = Date.now();
  calib.results = ROLES.map(({ key, short }) => {
    const n = live?.[key];
    const st = !nodeOnline(key) ? "offline" : n?.calState === 2 && (n.calAgeMin ?? 99) < 2 ? "ok" : n?.calState === 3 ? "moved" : "no reply";
    return { key, short, st, still: n?.calStillDps };
  });
  try { navigator.vibrate?.(200); } catch (e) {}
  tick(); if (after) after();
}
// Short text summary of the nodes' calibration states.
function calSummary() {
  if (!calib?.results) return "";
  return `<ul class="checklist">${calib.results.map((r) => `<li><span>${r.st === "ok" ? '<b class="ok">✓</b>' : '<b class="mid">!</b>'}</span><span>${r.short}</span>
    <span class="muted small">${r.st === "ok" ? "base set" : r.st === "moved" ? `moved (${r.still}°/s), try again` : r.st === "offline" ? "offline: phone time-stamps only" : "no reply"}</span></li>`).join("")}</ul>`;
}
// Table cells for one node's calibration: state, age, live tilt from the base.
function baseCells() {
  return ROLES.map(({ key, short }) => {
    const n = live?.[key];
    const has = n && n.tilt !== undefined && n.tilt >= 0;
    return `<div class="stat"><div class="v">${has ? n.tilt.toFixed(1) : "–"}<small>°</small></div>
      <div class="k">${short} · ${!n ? "no data" : n.calState === 1 ? "measuring" : has ? (n.calAgeMin >= 65534 ? "base stored" : `base set ${n.calAgeMin} min ago`) : "not calibrated"}</div></div>`;
  }).join("");
}
// Lab > Devices: body-position card (calibrate button, per-node tilt from the stored base).
function renderBase() {
  const el = $("labBase"); if (!el) return;
  const busy = calib && !calib.done;
  el.innerHTML = `<div class="card"><h2>Body position</h2>
    <p class="muted small">Tilt of each sensor from its calibrated base position, live. Stand still and press Calibrate after strapping on: it stores each node's gravity direction and gyro bias, and the analysis uses the same window as each run's reference posture.</p>
    <div class="stats">${baseCells()}</div>
    ${busy ? `<div class="bigcount">${calib.left}</div><p class="center muted">${calib.phase === "ready" ? "get ready, stand tall" : calib.phase === "still" ? "stand still" : "checking…"}</p>`
      : `${calSummary()}<button id="btnCalLab" class="primary">Calibrate base position</button>`}</div>`;
  if ($("btnCalLab")) $("btnCalLab").onclick = () => doCalibrate();
}

// ==================================================================== LIVE BODY MODEL (Lab > Live)
// Each node sends its low-passed gravity vector + its calibrated base (MsgPose -> hub -> /pose, ~4 Hz while open).
// Mounting: every board sits flat on the body with its z axis normal to the skin, so for the shins (z lateral) the
// sagittal swing is the rotation of gravity about z, and for the sacrum hub (z backwards) the pelvic obliquity is.
let pose = null, poseAt = 0, lastPoseCmd = 0, poseWanted = false;
const POSE_DEF = { hubObl: 1, hubTilt: 1, LSag: -1, LFront: -1, RSag: 1, RFront: 1 };
let poseFlip = { ...POSE_DEF, ...LS.get("stridePoseFlip", {}) };
const tgt = { obl: 0, tilt: 0, LSag: 0, LFront: 0, RSag: 0, RFront: 0 }, cur = { ...tgt };
let view = { yaw: -0.6, pitch: 0.25 };
const clamp1 = (v) => Math.max(-1, Math.min(1, v));
// Segment angles from a gravity vector relative to the calibrated base: in-plane and out-of-plane (deg).
function segAngles(p) {
  if (!p || !p.b || !p.g) return null;
  const b = p.b.map((v) => v / 10000);
  if (!b.some((v) => v)) return { uncal: true };
  const n = Math.hypot(...p.g); if (!n) return null;
  const g = p.g.map((v) => v / n);
  return {
    inPlane: Math.atan2(b[0] * g[1] - b[1] * g[0], b[0] * g[0] + b[1] * g[1]) * 180 / Math.PI,
    outPlane: (Math.asin(clamp1(g[2])) - Math.asin(clamp1(b[2]))) * 180 / Math.PI,
    tilt: Math.acos(clamp1(b[0] * g[0] + b[1] * g[1] + b[2] * g[2])) * 180 / Math.PI,
  };
}
// /pose listener: store the newest pose packet for each node.
function onPose(v) {
  pose = v; poseAt = Date.now();
  const h = segAngles(v?.hub), l = segAngles(v?.shinL), r = segAngles(v?.shinR);
  if (h && !h.uncal) { tgt.obl = poseFlip.hubObl * h.inPlane; tgt.tilt = poseFlip.hubTilt * h.outPlane; }
  if (l && !l.uncal) { tgt.LSag = poseFlip.LSag * l.inPlane; tgt.LFront = poseFlip.LFront * l.outPlane; }
  if (r && !r.uncal) { tgt.RSag = poseFlip.RSag * r.inPlane; tgt.RFront = poseFlip.RFront * r.outPlane; }
  if (currentView === "lab" && labPane === "live") renderPoseTable();
}
// While Lab > Live is open, renew the pose request every 30 s (the hub stops streaming on its own otherwise).
function poseKeepAlive() {
  const want = currentView === "lab" && labPane === "live";
  if (want && hubOnline() && Date.now() - lastPoseCmd > 30000) { lastPoseCmd = Date.now(); poseWanted = true; sendCmd("pose", "on"); }
  if (!want && poseWanted) { poseWanted = false; lastPoseCmd = 0; if (hubOnline()) sendCmd("pose", "off"); }
}
// Lab > Live: table of per-node angles, FSR contact and |B|.
function renderPoseTable() {
  const el = $("poseTable"); if (!el) return;
  const age = poseAt ? (Date.now() - poseAt) / 1000 : Infinity;
  const st = $("poseState");
  const anyUncal = ["hub", "shinL", "shinR"].some((k) => segAngles(pose?.[k])?.uncal);
  st.textContent = !pose ? (hubOnline() ? "starting…" : "hub offline") : age > 5 ? `last ${age.toFixed(0)} s ago` : anyUncal ? "calibrate first" : "live";
  st.className = "pill " + (pose && age <= 5 && !anyUncal ? "good" : "watch");
  const row = (name, p, a, b, la, lb) => {
    const s = segAngles(p);
    return `<tr><td><b>${name}</b>${p ? `<br><span class="muted small">${p.ageMs > 1500 ? "stale" : "ok"}</span>` : ""}</td>
      <td>${s && !s.uncal ? s.tilt.toFixed(1) + "°" : s?.uncal ? "–" : "no data"}</td><td>${la}: ${s && !s.uncal ? a.toFixed(1) + "°" : "–"}<br>${lb}: ${s && !s.uncal ? b.toFixed(1) + "°" : "–"}</td>
      <td>${p ? p.gyro + "°/s" : "–"}</td><td>${p && p.fsr ? `${p.fsr} ${p.contact ? "●" : "○"}` : "–"}${p && p.bmag ? `<br>|B| ${p.bmag} µT` : ""}</td></tr>`;
  };
  el.innerHTML = `<table class="tbl"><tr><th>Node</th><th>Tilt</th><th>Angles</th><th>Gyro</th><th>FSR / magnet</th></tr>
    ${row("Hub", pose?.hub, tgt.obl, tgt.tilt, "obliquity", "ant. tilt")}
    ${row("Left shin", pose?.shinL, tgt.LSag, tgt.LFront, "sagittal", "frontal")}
    ${row("Right shin", pose?.shinR, tgt.RSag, tgt.RFront, "sagittal", "frontal")}</table>`;
}
// Lab > Live: checkboxes to flip an axis sign if a node is mounted the other way round.
function renderFlips() {
  const el = $("poseFlips"); if (!el) return;
  const names = { hubObl: "Hub obliquity", hubTilt: "Hub tilt", LSag: "Left sagittal", LFront: "Left frontal", RSag: "Right sagittal", RFront: "Right frontal" };
  el.innerHTML = Object.keys(POSE_DEF).map((k) => `<label class="small"><input type="checkbox" data-flip="${k}" ${poseFlip[k] !== POSE_DEF[k] ? "checked" : ""}> ${names[k]}</label>`).join("");
  for (const c of el.querySelectorAll("[data-flip]")) c.onchange = () => { const k = c.dataset.flip; poseFlip[k] = c.checked ? -POSE_DEF[k] : POSE_DEF[k]; LS.set("stridePoseFlip", poseFlip); onPose(pose); };
}
// --- tiny 3D: x = right, y = up, z = forward (metres)
const rad = (d) => d * Math.PI / 180;
const rotX = (v, a) => [v[0], v[1] * Math.cos(a) - v[2] * Math.sin(a), v[1] * Math.sin(a) + v[2] * Math.cos(a)];
const rotZ = (v, a) => [v[0] * Math.cos(a) - v[1] * Math.sin(a), v[0] * Math.sin(a) + v[1] * Math.cos(a), v[2]];
const add = (a, b, k = 1) => [a[0] + k * b[0], a[1] + k * b[1], a[2] + k * b[2]];
const legDir = (sag, front, side) => { const t = rad(sag), f = rad(front); const v = [side * Math.sin(f), -Math.cos(t) * Math.cos(f), Math.sin(t) * Math.cos(f)]; const n = Math.hypot(...v); return v.map((x) => x / n); };
// Draw the pseudo-3D stick figure on the canvas (orbit with drag; feet black on contact).
function drawPose() {
  const cv = $("poseCanvas"); if (!cv || cv.offsetParent === null) return;
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * dpr) { cv.width = W * dpr; cv.height = H * dpr; }
  const ctx = cv.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, W, H);
  for (const k of Object.keys(cur)) cur[k] += 0.22 * (tgt[k] - cur[k]);   // smooth between 4 Hz updates
  const S = Math.min(W, H) / 2.3;
  const proj = (p) => { let v = [p[0], p[1] - 0.9, p[2]]; v = [v[0] * Math.cos(view.yaw) + v[2] * Math.sin(view.yaw), v[1], -v[0] * Math.sin(view.yaw) + v[2] * Math.cos(view.yaw)]; v = rotX(v, view.pitch); return [W / 2 + v[0] * S, H / 2 - v[1] * S + 10, v[2]]; };
  const line = (a, b, w, col, dash) => { const p = proj(a), q = proj(b); ctx.beginPath(); ctx.setLineDash(dash || []); ctx.strokeStyle = col; ctx.lineWidth = w; ctx.lineCap = "round"; ctx.moveTo(p[0], p[1]); ctx.lineTo(q[0], q[1]); ctx.stroke(); ctx.setLineDash([]); };
  // ground grid
  for (let i = -5; i <= 5; i++) { line([i * 0.15, 0, -0.75], [i * 0.15, 0, 0.75], 1, "#d6d6d6"); line([-0.75, 0, i * 0.15], [0.75, 0, i * 0.15], 1, "#d6d6d6"); }
  const P = [0, 0.95, 0];
  const pel = (v) => rotX(rotZ(v, rad(cur.obl)), rad(cur.tilt));
  const hipR = add(P, pel([0.11, 0, 0])), hipL = add(P, pel([-0.11, 0, 0]));
  const neck = add(P, pel([0, 0.52, 0])), head = add(P, pel([0, 0.64, 0]));
  const legs = [["L", -1, hipL, cur.LSag, cur.LFront, pose?.shinL], ["R", 1, hipR, cur.RSag, cur.RFront, pose?.shinR]].map(([k, side, hip, sag, fr, p]) => {
    const knee = add(hip, legDir(sag * 0.6, fr * 0.5, side), 0.44);   // thigh inferred
    const ankle = add(knee, legDir(sag, fr, side), 0.43);
    return { k, side, hip, knee, ankle, toe: add(ankle, [0, -0.02, 0.14]), contact: !!p?.contact, sensor: add(add(knee, legDir(sag, fr, side), 0.2), [side * 0.05, 0, 0]) };
  });
  line(neck, P, 5, "#111"); line(hipL, hipR, 6, "#111");
  const hp = proj(head); ctx.beginPath(); ctx.arc(hp[0], hp[1], 0.085 * S, 0, 7); ctx.fillStyle = "#111"; ctx.fill();
  line(add(neck, pel([-0.2, -0.05, 0])), add(neck, pel([0.2, -0.05, 0])), 4, "#9a9a9a");   // shoulders (not measured)
  for (const g of legs) {
    line(g.hip, g.knee, 4, "#9a9a9a", [6, 6]);
    line(g.knee, g.ankle, 6, "#111");
    line(g.ankle, g.toe, 5, g.contact ? "#111" : "#b8b8b8");
    const sp = proj(g.sensor); ctx.fillStyle = "#fff"; ctx.strokeStyle = "#111"; ctx.lineWidth = 2; ctx.fillRect(sp[0] - 6, sp[1] - 8, 12, 16); ctx.strokeRect(sp[0] - 6, sp[1] - 8, 12, 16);
  }
  const hs = proj(add(P, pel([0, 0, -0.09]))); ctx.fillStyle = "#fff"; ctx.strokeStyle = "#111"; ctx.lineWidth = 2; ctx.fillRect(hs[0] - 9, hs[1] - 7, 18, 14); ctx.strokeRect(hs[0] - 9, hs[1] - 7, 18, 14);
  // magnet link between the ankles
  line(legs.at(0).ankle, legs.at(1).ankle, 1.5, "#8a8a8a", [3, 4]);
  if (pose?.shinR?.bmag) { const a = legs.at(0).ankle, b = legs.at(1).ankle, m = proj([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2]); ctx.fillStyle = "#555"; ctx.font = "12px Inter, system-ui"; ctx.textAlign = "center"; ctx.fillText(`|B| ${pose.shinR.bmag} µT`, m[0], m[1] + 22); }
  ctx.fillStyle = "#8a8a8a"; ctx.font = "11px Inter, system-ui"; ctx.textAlign = "left";
  ctx.fillText(`pelvis ${cur.obl.toFixed(1)}° / ${cur.tilt.toFixed(1)}°   L shank ${cur.LSag.toFixed(1)}°   R shank ${cur.RSag.toFixed(1)}°`, 12, H - 12);
}
// requestAnimationFrame loop for the stick figure while Lab > Live is visible.
function poseLoop() { if (currentView === "lab" && labPane === "live") { drawPose(); requestAnimationFrame(poseLoop); } }
(() => {
  const cv = $("poseCanvas"); let drag = null;
  cv.addEventListener("pointerdown", (e) => { drag = [e.clientX, e.clientY, view.yaw, view.pitch]; cv.setPointerCapture(e.pointerId); });
  cv.addEventListener("pointermove", (e) => { if (!drag) return; view.yaw = drag[2] + (e.clientX - drag[0]) / 150; view.pitch = Math.max(-0.2, Math.min(1.2, drag[3] + (e.clientY - drag[1]) / 200)); });
  cv.addEventListener("pointerup", () => { drag = null; });
  $("pvIso").onclick = () => { view = { yaw: -0.6, pitch: 0.25 }; };
  $("pvFront").onclick = () => { view = { yaw: Math.PI, pitch: 0.05 }; };
  $("pvSide").onclick = () => { view = { yaw: -Math.PI / 2, pitch: 0.05 }; };
  $("pvCal").onclick = () => doCalibrate();
})();

// ==================================================================== RUN (live flow)
// Stages: prepare (sensor checklist, New session) → calibrate (stand still + 3 hops) → live (timer, steps, cadence,
// balance) → done. Every step is stamped on the phone, so the flow keeps working out of Wi-Fi range.
let quickCal = null;          // { id, left } while a calibration countdown runs
// The run in progress on this phone (kept in localStorage so a reload doesn't lose it).
function activeRun() { return LS.get("strideActiveRun", null); }
function setActiveRun(r) { LS.set("strideActiveRun", r); renderRun(); }

// Pre-run checklist items: hub linked, all nodes online, batteries, storage, clock, calibration.
function checklist() {
  const L = live || {};
  const items = [];
  const hubOn = hubOnline();
  items.push([hubOn, "Hub connected", hubOn ? (L.net?.ssid || "online") : (live ? "last seen " + ago(hubAgeMs()) + " ago" : "not seen yet")]);
  for (const k of ["shinL", "shinR"]) {
    const n = L[k], on = nodeOnline(k);
    items.push([on, `${k === "shinL" ? "Left" : "Right"} shin linked`, on ? `${n.rssi} dBm` : "not heard"]);
  }
  const low = ROLES.filter(({ key }) => L[key]?.battMv && L[key].battMv < 3600).map(({ short }) => short);
  items.push([ROLES.every(({ key }) => L[key]?.battMv) && !low.length, "Batteries", low.length ? "low: " + low.join(", ") :
    ROLES.map(({ key, short }) => `${short} ${L[key]?.battMv ? battPct(L[key].battMv) + "%" : "–"}`).join(" · ")]);
  const mins = ROLES.map(({ key, bytesPerS }) => L[key]?.flashFreeKb ? Math.floor(L[key].flashFreeKb * 1024 / bytesPerS / 60) : null).filter((x) => x !== null);
  items.push([mins.length === 3 && Math.min(...mins) >= 30, "Storage", mins.length ? `room for ${Math.min(...mins)} min` : "–"]);
  items.push([!!L.net?.timeOk, "Clock synced", L.net?.timeOk ? "NTP" : "no"]);
  return items;
}

// Run view: the guided flow, one stage at a time.
function renderRun() {
  if (currentView !== "run") return;
  const r = activeRun();
  const el = $("runFlow");
  const hubSess = live?.hub?.session, hubState = live?.hub?.state;
  // the hub started a session on its own (button) while we were idle
  if (!r && hubOnline() && hubSess && hubState === "running") { setActiveRun({ sid: hubSess, t0: Date.now(), cal: [], fromHub: true }); return; }
  const stage = !r ? "prepare" : r.t1 ? "done" : r.t0 ? "live" : "calibrate";
  const bar = `<div class="steps3">${["prepare", "calibrate", "live"].map((s, i) => `<span class="${["prepare", "calibrate", "live", "done"].indexOf(stage) >= i ? "on" : ""}"></span>`).join("")}</div>`;

  if (stage === "prepare") {
    const items = checklist();
    const canNew = hubOnline() && hubState !== "running";
    el.innerHTML = bar + `<div class="card"><h2>Before you run</h2>
      <ul class="checklist">${items.map(([ok, t, d]) => `<li><span>${ok ? '<b class="ok">●</b>' : '<b class="mid">○</b>'}</span><span>${t}</span><span class="muted small">${esc(d)}</span></li>`).join("")}</ul>
      <p class="muted small">Hub flat on the sacrum, shin nodes on the outside of each shin, magnet on the inside of the left ankle, shoes laced as for running.</p>
      <button id="rPrepare" class="primary big block" ${canNew ? "" : "disabled"}>Prepare sensors</button>
      ${hubOnline() ? "" : `<p class="small">Sensors not in Wi-Fi range? Press the hub's button once: it starts a session and a run by itself, and the run appears here after you sync.</p>`}
      ${hubSess && hubState !== "running" ? `<button id="rUseOpen" class="block">Use the open session ${esc(hubSess)}</button>` : ""}
    </div>`;
    $("rPrepare").onclick = async () => {
      setActiveRun({ sid: "", t0: 0, cal: [], preparedAt: Date.now() });
      await sendCmd("new_session");
    };
    if ($("rUseOpen")) $("rUseOpen").onclick = () => setActiveRun({ sid: hubSess, t0: 0, cal: [] });
    return;
  }

  if (stage === "calibrate") {
    const doneIds = r.cal || [];
    const ready = !!r.sid || !!hubSess;
    if (!r.sid && hubSess && Date.now() - (r.preparedAt || 0) < 60000) { r.sid = hubSess; LS.set("strideActiveRun", r); }
    const busy = (calib && !calib.done) || quickCal;
    el.innerHTML = bar + `<div class="card">
      <h2 class="flex">Calibrate <span class="pill ${ready ? "good" : "watch"}">${ready ? "session " + esc(r.sid || hubSess) : "waiting for the hub…"}</span></h2>
      ${calib && !calib.done ? `<div class="bigcount">${calib.left}</div><p class="center muted">${calib.phase === "ready" ? "get ready: stand tall, feet hip-width" : calib.phase === "still" ? "stand still" : "checking the sensors…"}</p>`
      : quickCal ? `<div class="bigcount">${quickCal.left}</div><p class="center muted">3 small hops</p>`
      : `<ul class="checklist">
          <li><span>${doneIds.includes("still") ? '<b class="ok">✓</b>' : '<b class="muted">1</b>'}</span><span>Set base position<br><span class="muted small">Stand tall and still for 5 s. Each sensor stores its resting angle and gyro bias.</span></span>
            <button id="rCal" class="${doneIds.includes("still") ? "" : "primary"}">${doneIds.includes("still") ? "Redo" : "Calibrate"}</button></li>
          <li><span>${doneIds.includes("hops") ? '<b class="ok">✓</b>' : '<b class="muted">2</b>'}</span><span>3 small hops<br><span class="muted small">Lines up the three sensors' clocks.</span></span>
            <button id="rHops">${doneIds.includes("hops") ? "Redo" : "6 s"}</button></li></ul>
        ${doneIds.includes("still") ? calSummary() : ""}
        <div class="stats">${baseCells()}</div>`}
      <button id="rStart" class="primary big block" ${busy ? "disabled" : ""}>Start run</button>
      <p class="muted small">Then start the run on your watch (Google Health) too, so pace, route and heart rate can be matched.</p>
      <button id="rCancel" class="link">Cancel</button>
    </div>`;
    if ($("rCal")) $("rCal").onclick = () => doCalibrate(() => { const q = activeRun(); if (q) { q.cal = [...new Set([...(q.cal || []), "still"])]; setActiveRun(q); } });
    if ($("rHops")) $("rHops").onclick = () => runQuickCal({ id: "hops", title: "3 small hops", secs: 6 });
    $("rStart").onclick = () => {
      phoneMark("run_start");
      sendCmd("start");
      r.t0 = Date.now(); r.sid = r.sid || hubSess || knownSession || ""; setActiveRun(r);
      try { navigator.vibrate?.(150); } catch (e) {}
    };
    $("rCancel").onclick = () => { if (confirm("Cancel this run?")) { quickCal = null; setActiveRun(null); } };
    return;
  }

  if (stage === "live") { renderRunLive(); return; }

  // done
  const dur = (r.t1 - r.t0) / 1000;
  el.innerHTML = bar + `<div class="card center-text">
    <h1>Run recorded</h1>
    <div class="stats"><div class="stat"><div class="v">${fmtDur(dur)}</div><div class="k">time</div></div>
      <div class="stat"><div class="v">${r.steps ?? "–"}</div><div class="k">steps seen live</div></div></div>
    <p class="small">The full 208 Hz data is on the sensors. When they are back on home Wi-Fi they upload by themselves, the analysis server processes the run, and your form report appears in Runs a minute later.</p>
    <button id="rDone" class="primary big block">Done</button>
  </div>`;
  $("rDone").onclick = () => { setActiveRun(null); show("home"); };
}

// In-run calibration step: countdown and calibrate command, without leaving the Run view.
async function runQuickCal(s) {
  if (quickCal) return;
  const r = activeRun(); if (!r) return;
  quickCal = { id: s.id, left: 3 }; renderRun();
  for (let k = 3; k > 0; k--) { quickCal.left = k; renderRun(); await sleep(1000); }
  phoneMark(`cal_${s.id}_start`);
  if (hubOnline()) sendCmd("mark", `cal_${s.id}_start`);
  for (let k = s.secs; k > 0; k--) { quickCal.left = k; renderRun(); await sleep(1000); }
  phoneMark(`cal_${s.id}_end`);
  if (hubOnline()) sendCmd("mark", `cal_${s.id}_end`);
  try { navigator.vibrate?.(200); } catch (e) {}
  quickCal = null;
  r.cal = [...new Set([...(r.cal || []), s.id])]; setActiveRun(r);
}

// Run view while running: timer, cadence, steps and contact time per leg, left/right balance.
function renderRunLive() {
  const r = activeRun(); if (!r || !r.t0 || r.t1) return;
  const el = $("runFlow");
  const sec = (Date.now() - r.t0) / 1000;
  const rows = stepRows.filter((x) => x.arrival >= r.t0);
  const recent = (leg) => rows.filter((x) => x.leg === leg).slice(-12);
  const med = (a) => stMed(a);
  const strideL = med(recent("L").map((x) => x.strideMs).filter((x) => x > 300 && x < 2000));
  const strideR = med(recent("R").map((x) => x.strideMs).filter((x) => x > 300 && x < 2000));
  const strides = [strideL, strideR].filter(Boolean);
  const cad = strides.length ? 120000 / (strides.reduce((a, b) => a + b, 0) / strides.length) : null;
  const stL = med(recent("L").map((x) => x.stanceMs).filter((x) => x > 50 && x < 1500));
  const stR = med(recent("R").map((x) => x.stanceMs).filter((x) => x > 50 && x < 1500));
  const nL = rows.filter((x) => x.leg === "L").length, nR = rows.filter((x) => x.leg === "R").length;
  const lastStep = rows.length ? rows[rows.length - 1].arrival : 0;
  const streaming = hubOnline() && Date.now() - lastStep < 8000;
  const state = streaming ? '<span class="ok">● live from the sensors</span>' : hubOnline() ? '<span class="mid">● sensors connected, waiting for steps</span>'
    : '<span class="muted">● recording on the sensors (out of Wi-Fi range is normal)</span>';
  const balL = stL && stR ? (100 * stL / (stL + stR)) : 50;
  r.steps = nL + nR; LS.set("strideActiveRun", r);
  el.innerHTML = `<div class="livehead"><div class="timer">${fmtDur(sec)}</div><div class="livestate">${state}</div></div>
    <div class="livegrid">
      <div class="stat"><div class="v">${cad ? Math.round(cad) : "–"}<small>spm</small></div><div class="k">cadence (target ${targets.cadence})</div></div>
      <div class="stat"><div class="v">${nL + nR}</div><div class="k">steps · L ${nL} · R ${nR}</div></div>
      <div class="stat"><div class="v">${stL ? Math.round(stL) : "–"}<small>ms</small></div><div class="k">left ground contact</div></div>
      <div class="stat"><div class="v">${stR ? Math.round(stR) : "–"}<small>ms</small></div><div class="k">right ground contact</div></div>
    </div>
    <div class="card"><div class="row" style="justify-content:space-between"><span class="small">Left ${stL && stR ? balL.toFixed(0) + "%" : ""}</span><span class="small muted">contact-time balance</span><span class="small">${stL && stR ? (100 - balL).toFixed(0) + "%" : ""} Right</span></div>
      <div class="lrbar"><div class="l" style="width:${balL}%"></div><div class="r" style="width:${100 - balL}%;justify-self:start"></div></div></div>
    <button id="rStop" class="danger big block">Stop run</button>
    <p class="muted small center-text">Live numbers come from the shin FSRs via the hub. Landing angle, pelvic drop and step width are worked out from the full 208 Hz data after sync.</p>`;
  $("rStop").onclick = () => {
    if (!confirm("Stop the run?")) return;
    phoneMark("run_stop"); sendCmd("stop");
    r.t1 = Date.now(); setActiveRun(r);
  };
}
// Format seconds as m:ss or h:mm:ss.
function fmtDur(s) { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); }

// ==================================================================== run assessment
const num = (x) => (typeof x === "number" && Number.isFinite(x) ? x : null);
const f1 = (x, d = 1) => (num(x) === null ? "–" : x.toFixed(d));
// RTDB turns arrays with gaps into objects: normalise back to arrays of length n
function len(o) { return Array.isArray(o) ? o.length : o ? Math.max(-1, ...Object.keys(o).map(Number)) + 1 : 0; }
// RTDB returns arrays with gaps as objects: turn either into a dense array of length n.
function arr(o, n) { if (Array.isArray(o) && o.length === n) return o.map((v) => (v === undefined ? null : v)); return Array.from({ length: n }, (_, i) => (o && o[i] !== undefined ? o[i] : null)); }
// Demo runs (flag `demo`): real GPS trace + generated gait data, for testing the dashboard. Kept out of baselines;
// shown in Trends only when "Include demo runs" is ticked.
const isDemo = (r) => !!(r && (r.demo || r.emulated));
let trendsDemo = false;
// Measured runs only (demo runs excluded), newest first.
function runList() { return Object.values(runs).filter((r) => r && r.sid && !isDemo(r)).sort((a, b) => (b.start_utc || 0) - (a.start_utc || 0)); }
// Demo runs (generated gait on real GPS), kept separate from measured data everywhere.
function emuList() { return Object.values(runs).filter((r) => r && r.sid && isDemo(r)).sort((a, b) => (a.duration_s || 0) - (b.duration_s || 0)); }
const demoName = (r) => esc(r.demo_info?.label || r.emulation?.run_id?.replaceAll("_", " ") || r.sid);
const EMU_BANNER = (r) => `<div class="card emubanner"><span class="pill">DEMO</span> Real GPS route and pace from ${esc(r.demo_info?.gps_source?.split(" (")[0] || "Strava")}; gait data generated to match run 1, not measured by the Stride sensors.</div>`;
// Mean of a metric for one leg of a run.
function legVal(r, leg, key) { const v = r.legs?.[leg]?.[key]; return v && typeof v === "object" ? num(v.mean) : null; }
const F = "compl_tau2";

// The runner's median of a metric over their other measured runs (the reference for insights).
function personalBaseline(key, exceptSid) {
  const v = runList().filter((r) => r.sid !== exceptSid).map((r) => num(r.headline?.[key])).filter((x) => x !== null).sort((a, b) => a - b);
  return v.length ? v[Math.floor(v.length / 2)] : null;
}

// Score a run's metrics against the runner's targets and baseline (good / watch / work on).
function assess(r) {
  const h = r.headline || {};
  const M = [];
  // cadence
  if (num(h.cadence_spm) !== null) {
    const c = h.cadence_spm, t = targets.cadence;
    M.push({ key: "cadence", name: "Cadence", val: f1(c, 0), unit: "spm", level: c >= t - 3 ? "good" : c >= t - 10 ? "watch" : "high",
      lr: [legVal(r, "L", "cadence_spm"), legVal(r, "R", "cadence_spm")], gauge: [140, 200, t - 3, 195, c],
      text: c >= t - 3 ? "Quick, light turnover." : `About ${Math.round(100 * (t - c) / c)} % below your target. A 5–10 % higher cadence shortens the stride and lowers loading at the knee and hip.` });
  }
  // landing angle (overstride proxy), judged against the runner's own baseline
  if (num(h.landing_angle_deg) !== null) {
    const v = h.landing_angle_deg, b = personalBaseline("landing_angle_deg", r.sid);
    const d = b === null ? 0 : v - b;
    M.push({ key: "landing", name: "Shin angle at landing", val: f1(v), unit: "°", level: b === null ? "info" : d <= 2 ? "good" : d <= 5 ? "watch" : "high",
      lr: [legVal(r, "L", `shank_icrel_deg_${F}`), legVal(r, "R", `shank_icrel_deg_${F}`)],
      text: (b === null ? "First run: this sets your baseline. " : `${d >= 0 ? "+" : ""}${d.toFixed(1)}° vs your usual ${b.toFixed(1)}°. `) +
        "How far the shin is tipped forward when the foot lands, measured from mid-stance. Bigger = foot landing further ahead of the knee (overstriding)." });
  }
  // pelvic drop
  if (num(h.pelvic_drop_deg) !== null) {
    const v = h.pelvic_drop_deg, t = targets.drop;
    M.push({ key: "drop", name: "Pelvic drop", val: f1(v), unit: "°", level: v <= t - 1 ? "good" : v <= t + 1 ? "watch" : "high",
      lr: [legVal(r, "L", `pdrop_exc_deg_${F}`), legVal(r, "R", `pdrop_exc_deg_${F}`)], gauge: [0, 14, 0, t - 1, v],
      text: v <= t - 1 ? "The hips stay level when you land." : "The opposite hip dips when each foot lands. Larger drops are linked with running knee and hip injuries; hip-abductor strength work helps." });
  }
  // step width
  if (num(h.step_width_cm) !== null) {
    const v = h.step_width_cm, t = targets.width;
    M.push({ key: "width", name: "Step width", val: f1(v), unit: "cm", level: v >= t + 1 ? "good" : v >= t - 1 ? "watch" : "high", gauge: [0, 20, t + 1, 16, v],
      text: `Gap between the ankles as the legs pass, from the magnet. ${v < t ? "Narrow: close to crossing over the midline, which loads the shin and outer thigh." : "Feet land either side of the midline."}` +
        (num(h.step_width_p10_cm) !== null ? ` Narrowest 10 % of steps: ${h.step_width_p10_cm.toFixed(1)} cm.` : "") });
  }
  // contact time
  if (num(h.stance_ms) !== null) {
    M.push({ key: "stance", name: "Ground contact", val: f1(h.stance_ms, 0), unit: "ms", level: "info",
      lr: [legVal(r, "L", "stance_ms"), legVal(r, "R", "stance_ms")],
      text: `Duty factor ${f1(h.duty_factor, 2)}: you are on the ground for ${Math.round(100 * (h.duty_factor || 0))} % of each stride.` });
  }
  // symmetry
  const sym = h.symmetry_pct || {};
  const worst = Object.entries(sym).filter(([, v]) => num(v) !== null).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]))[0];
  if (worst) {
    const v = Math.abs(worst[1]), t = targets.sym;
    M.push({ key: "sym", name: "Left/right balance", val: f1(v, 0), unit: "%", level: v <= t / 2 ? "good" : v <= t ? "watch" : "high",
      text: `Largest difference: ${({ stance: "ground contact", landing: "landing angle", pelvic_drop: "pelvic drop" })[worst[0]]}, ${worst[1] > 0 ? "right" : "left"} side higher.` });
  }
  return M;
}

// Plain-language findings for a run: fatigue trends (Mann–Whitney), asymmetry, sleep and HRV context.
function insights(r) {
  const out = [];
  const M = assess(r);
  for (const m of M.filter((m) => m.level === "high" || m.level === "watch").slice(0, 2))
    out.push({ ic: m.level === "high" ? "⚠️" : "👀", title: `${m.name}: ${m.val} ${m.unit}`, text: m.text });
  // fatigue: first vs last 20 %
  const T = r.trend || {};
  for (const leg of Object.keys(T)) {
    const tr = T[leg] || {};
    const dp = tr[`pdrop_exc_deg_${F}`], la = tr[`shank_icrel_deg_${F}`], st = tr.stance_ms;
    const ch = (o, d) => o && num(o.last20_mean) !== null && o.last20_mean - o.first20_mean > d && o.p_mannwhitney < 0.05;
    if (ch(dp, 1))
      out.push({ ic: "🔋", title: "Hips tired late in the run", text: `Pelvic drop rose from ${dp.first20_mean.toFixed(1)}° to ${dp.last20_mean.toFixed(1)}° between the first and last fifth of the run. Hip-abductor fatigue is the usual cause.` });
    if (ch(la, 3))
      out.push({ ic: "🔋", title: "Longer reach late in the run", text: `Landing angle grew from ${la.first20_mean.toFixed(1)}° to ${la.last20_mean.toFixed(1)}° as you tired.` });
    if (ch(st, 15))
      out.push({ ic: "🔋", title: "Heavier contacts late on", text: `Ground contact went from ${Math.round(st.first20_mean)} to ${Math.round(st.last20_mean)} ms.` });
    break;
  }
  const c = r.context || {};
  if (num(c.sleep_h) !== null && c.sleep_h < 6.5) out.push({ ic: "😴", title: `Short night (${c.sleep_h} h)`, text: "Form usually fades sooner after short sleep: compare this run with your well-rested ones in Trends." });
  if (num(c.hrv_ms) !== null && num(c.hrv_ms_28d) !== null && c.hrv_ms < 0.85 * c.hrv_ms_28d)
    out.push({ ic: "❤️", title: "HRV below your usual", text: `${c.hrv_ms} ms vs a 28-day average of ${c.hrv_ms_28d} ms: your body was still recovering.` });
  if (!out.length && M.length) out.push({ ic: "✅", title: "Form looks steady", text: "Nothing outside your targets on this run." });
  return out;
}

// ==================================================================== SVG charts
function lineChart({ x, series, height = 140, band = null, yfmt = (v) => v.toFixed(0), invert = false, xlab = "min", xticks = null, vlines = null, hlines = null, ylim = null, width = 340 }) {
  const W = width, H = height, P = { l: 34, r: 10, t: 8, b: 18 };
  const xs = x.map(num);
  const ys = series.flatMap((s) => s.y.map(num)).filter((v) => v !== null);
  const allx = series.flatMap((s) => (s.x || x).map(num)).filter((v) => v !== null);
  if (!ys.length) return '<p class="muted small">No data.</p>';
  const hv = (hlines || []).map((h) => h.y);
  let lo = Math.min(...ys, ...(band ? band : []), ...hv), hi = Math.max(...ys, ...(band ? band : []), ...hv);
  if (ylim) { lo = ylim[0]; hi = ylim[1]; }
  if (hi - lo < 1e-6) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.1; lo -= pad; hi += pad;
  const x0 = Math.min(...allx), x1 = Math.max(...allx);
  const X = (v) => P.l + (W - P.l - P.r) * (x1 > x0 ? (v - x0) / (x1 - x0) : 0.5);
  const Y = (v) => invert ? P.t + (H - P.t - P.b) * (v - lo) / (hi - lo) : H - P.b - (H - P.t - P.b) * (v - lo) / (hi - lo);
  let g = "";
  for (let i = 0; i <= 3; i++) { const v = lo + (hi - lo) * i / 3; g += `<line class="grid" x1="${P.l}" x2="${W - P.r}" y1="${Y(v)}" y2="${Y(v)}"/><text x="${P.l - 4}" y="${Y(v) + 3}" text-anchor="end">${yfmt(v)}</text>`; }
  if (xticks) for (const [v, lab] of xticks) g += `<text x="${X(v)}" y="${H - 4}" text-anchor="middle">${lab}</text>`;
  else for (let i = 0; i <= 4; i++) { const v = x0 + (x1 - x0) * i / 4; g += `<text x="${X(v)}" y="${H - 4}" text-anchor="middle">${v.toFixed(x1 - x0 < 5 ? 1 : 0)}${i === 4 ? " " + xlab : ""}</text>`; }
  for (const v of vlines || []) if (v >= x0 && v <= x1) g += `<line x1="${X(v)}" x2="${X(v)}" y1="${P.t}" y2="${H - P.b}" stroke="#111" stroke-opacity=".25" stroke-width="1"/>`;
  for (const h of hlines || []) g += `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(h.y)}" y2="${Y(h.y)}" stroke="${h.color || "#111"}" stroke-width="1.2" ${h.dash ? 'stroke-dasharray="4 3"' : ""}/>${h.label ? `<text x="${W - P.r}" y="${Y(h.y) - 3}" text-anchor="end">${h.label}</text>` : ""}`;
  if (band) g += `<rect class="band" x="${P.l}" width="${W - P.l - P.r}" y="${Math.min(Y(band[0]), Y(band[1]))}" height="${Math.abs(Y(band[1]) - Y(band[0]))}"/>`;
  for (const s of series) {
    const xs = (s.x || x).map(num);
    let d = "", pen = false;
    s.y.forEach((v, i) => { v = num(v); const xv = xs[i]; if (v === null || xv === null) { pen = false; return; } d += (pen ? "L" : "M") + X(xv).toFixed(1) + " " + Y(v).toFixed(1); pen = true; });
    g += s.dots ? s.y.map((v, i) => num(v) === null || xs[i] === null ? "" : `<circle cx="${X(xs[i])}" cy="${Y(v)}" r="${s.r || 1.6}" fill="${s.color}" opacity="${s.op || 0.8}"/>`).join("")
      : `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" ${s.dash ? 'stroke-dasharray="4 3"' : ""} stroke-linejoin="round"/>`;
  }
  return `<svg class="chart" viewBox="0 0 ${W} ${H}">${g}</svg>`;
}
const CL = "var(--L)", CR = "var(--R)", CA = "var(--accent)";
const legend = (items) => `<div class="legend">${items.map(([c, t]) => `<span><i style="background:${c}"></i>${t}</span>`).join("")}</div>`;

// ==================================================================== HOME
let lastSyncAt = 0;
// Home: sync status bar and Sync now button.
function renderSyncBar() {
  const info = $("syncInfo"), btn = $("btnSync"); if (!info) return;
  const waiting = ROLES.reduce((a, { key }) => a + (nodeOnline(key) ? (live?.[key]?.pending || 0) : 0), 0);
  const uploading = ROLES.some(({ key }) => live?.[key]?.state === "uploading");
  const open = !!live?.hub?.session, running = live?.hub?.state === "running";
  const busy = Date.now() - lastSyncAt < 30000;
  info.textContent = !hubOnline() ? "sensors offline" : running ? "stop the run first" : open ? "close the session first (Stop)" :
    uploading || busy ? "uploading over Wi-Fi…" : waiting ? `${waiting} session${waiting > 1 ? "s" : ""} on the sensors` : "everything synced";
  btn.disabled = !hubOnline() || running || open || busy;
}
$("btnSync").onclick = () => {
  lastSyncAt = Date.now();
  sendCmd("upload");
  renderSyncBar();
};
// Home: sensor cards with product image, battery and status.
function renderHomeSensors() {
  renderSyncBar();
  const el = $("homeSensors"); if (!el) return;
  el.innerHTML = ROLES.map(({ key, short, img }) => {
    const n = live?.[key], on = nodeOnline(key);
    const st = on ? (n.state === "running" ? "mid" : "on") : "off";
    return `<div class="chip" data-go="lab"><img src="${img}" alt=""><b><span class="dot ${st}"></span>${short}</b><span class="batt">${n?.battMv ? battPct(n.battMv) + " %" : "–"}</span>
      <span class="muted"> · ${on ? (n.state === "running" ? "recording" : "ready") : "offline"}</span></div>`;
  }).join("");
  for (const c of el.querySelectorAll("[data-go]")) c.onclick = () => { show("lab"); showLab("devices"); };
}
// Home view.
function renderHome() {
  const name = (auth.currentUser?.displayName || "").split(" ")[0];
  const hr = new Date().getHours();
  $("helloLine").textContent = `${hr < 12 ? "Good morning" : hr < 18 ? "Good afternoon" : "Good evening"}${name ? ", " + name : ""}`;
  const list = runList();
  const r = list[0];
  const ar = activeRun();
  $("helloSub").textContent = ar && ar.t0 && !ar.t1 ? "Run in progress" : list.length ? `${list.length} analysed run${list.length > 1 ? "s" : ""}` : "Ready for your first run";
  $("btnHomeRun").textContent = ar && ar.t0 && !ar.t1 ? "Back to the run" : "Start a run";
  renderHomeSensors();
  if (!r) {
    $("homeLast").innerHTML = `<div class="card empty"><h2>No runs yet</h2><p class="muted small">Strap on the three sensors and press Start a run. After you sync at home, your form report appears here.</p></div>`;
  } else {
    const ins = insights(r)[0];
    $("homeLast").innerHTML = `<div class="card runcard" id="homeLastCard"><h2>Last run <span>${fmtWhen(r.start_utc)}</span></h2>
      ${statsGrid(r, true)}
      ${ins ? `<div class="insight"><span class="ic">${ins.ic}</span><span><b>${esc(ins.title)}</b>${esc(ins.text)}</span></div>` : ""}</div>`;
    $("homeLastCard").onclick = () => openRun(r.sid);
  }
  const c = r?.context || {};
  const ctxBits = [];
  if (num(c.sleep_h) !== null) ctxBits.push(`<div class="stat"><div class="v">${c.sleep_h}<small>h</small></div><div class="k">sleep before</div></div>`);
  if (num(c.hrv_ms) !== null) ctxBits.push(`<div class="stat"><div class="v">${c.hrv_ms}<small>ms</small></div><div class="k">HRV (28-d ${c.hrv_ms_28d ?? "–"})</div></div>`);
  if (num(c.rhr_bpm) !== null) ctxBits.push(`<div class="stat"><div class="v">${c.rhr_bpm}<small>bpm</small></div><div class="k">resting HR</div></div>`);
  if (c.weather && num(c.weather.temp_c) !== null) ctxBits.push(`<div class="stat"><div class="v">${Math.round(c.weather.temp_c)}<small>°C</small></div><div class="k">wind ${Math.round(c.weather.wind_kmh ?? 0)} km/h</div></div>`);
  $("homeContext").innerHTML = ctxBits.length ? `<div class="card"><h2>Conditions on that run</h2><div class="stats">${ctxBits.join("")}</div></div>` : "";
  $("homePending").innerHTML = pendingRuns().slice(0, 3).map(pendingCard).join("");
  renderSync();
}
// Format a run's start time for headings.
function fmtWhen(ms) {
  if (!ms) return "";
  const d = new Date(ms), now = new Date();
  const day = d.toDateString() === now.toDateString() ? "Today" : d.toDateString() === new Date(now - 86400000).toDateString() ? "Yesterday" : d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
  return `${day}, ${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
}
// Headline numbers of a run (duration, strides, cadence, contact time, form metrics).
function statsGrid(r, compact) {
  const h = r.headline || {}, c = r.context || {};
  const lv = Object.fromEntries(assess(r).map((m) => [m.key, m.level]));
  const cell = (v, u, k, key) => `<div class="stat ${lv[key] && lv[key] !== "info" ? lv[key] : ""}"><div class="v">${v}<small>${u}</small></div><div class="k">${k}</div></div>`;
  return `<div class="stats">
    ${cell(fmtDur(r.duration_s || 0), "", "time", "")}
    ${num(c.distance_km) !== null ? cell(c.distance_km.toFixed(2), "km", "distance", "") : ""}
    ${num(c.pace_min_km) !== null ? cell(fmtPace(c.pace_min_km), "/km", "pace", "") : ""}
    ${cell(f1(h.cadence_spm, 0), "spm", "cadence", "cadence")}
    ${cell(f1(h.landing_angle_deg), "°", "landing angle", "landing")}
    ${cell(f1(h.pelvic_drop_deg), "°", "pelvic drop", "drop")}
    ${num(h.step_width_cm) !== null ? cell(f1(h.step_width_cm), "cm", "step width", "width") : ""}
    ${compact ? "" : cell(f1(h.stance_ms, 0), "ms", "ground contact", "stance")}
  </div>`;
}
const fmtPace = (p) => `${Math.floor(p)}:${String(Math.round((p % 1) * 60)).padStart(2, "0")}`;

// pending = runs started on the phone (phone marks) that have no analysed summary yet
function pendingRuns() {
  const all = [...phoneMarks, ...Object.values(cloudMarks || {})];
  const by = {};
  for (const m of all) {
    if (!m || !m.label) continue;
    const k = m.session || ("day-" + new Date(m.utc_ms).toDateString());
    (by[k] ||= { sid: m.session, t0: null, t1: null });
    if (m.label === "run_start") by[k].t0 = Math.min(by[k].t0 ?? Infinity, m.utc_ms);
    if (m.label === "run_stop") by[k].t1 = Math.max(by[k].t1 ?? 0, m.utc_ms);
  }
  return Object.values(by).filter((p) => p.t0 && !(p.sid && (runs[p.sid] || uploads[p.sid]))).sort((a, b) => b.t0 - a.t0);
}
// Card for a run recorded on this phone that has not been uploaded yet.
function pendingCard(p) {
  return `<div class="card"><h2 class="flex">${fmtWhen(p.t0)} <span class="pill watch">waiting for sync</span></h2>
    <p class="muted small">${p.t1 ? fmtDur((p.t1 - p.t0) / 1000) + " recorded" : "no stop recorded"}${p.sid ? " · session " + esc(p.sid) : ""}. It uploads when the sensors are back on home Wi-Fi.</p></div>`;
}

// ==================================================================== HISTORY
function renderHistory() {
  const list = runList();
  const pend = pendingRuns();
  if (!list.length && !pend.length && !syncSessions().length && !emuList().length) { $("historyList").innerHTML = `<div class="card empty"><p class="muted">No runs yet.</p></div>`; return; }
  const syncing = syncSessions();
  $("historyList").innerHTML = (syncing.length ? `<div class="card"><h2>Syncing</h2>${syncing.map(({ sid, u }) => syncLine(sid, u)).join("")}</div>` : "") +
    pend.map(pendingCard).join("") + list.map((r) =>
    `<div class="card runcard" data-run="${esc(r.sid)}"><h2>${fmtWhen(r.start_utc) || esc(r.sid)} <span>${r.headline?.strides ?? ""} strides</span></h2>${statsGrid(r, true)}</div>`).join("") +
    (emuList().length ? `<h3 class="sectionlabel">Demo runs</h3>` + emuList().map((r) =>
    `<div class="card runcard emu" data-run="${esc(r.sid)}"><h2>${demoName(r)} <span class="pill">DEMO</span></h2>${statsGrid(r, true)}</div>`).join("") : "");
  for (const c of document.querySelectorAll("[data-run]")) c.onclick = () => openRun(c.dataset.run);
}

// ==================================================================== RUN DETAIL
let detailSid = null;
// Open a run's dashboard.
function openRun(sid) { detailSid = sid; show("detail", sid); renderDetail(); }
// ==================================================================== RUN DASHBOARD (Runs > a run)
// Every panel is computed in the browser from the run's per-stride table, so the filters (leg, running strides only,
// time window, smoothing, outlier rejection, orientation filter) apply to every chart and statistic at once.
const FILTER_NAMES = ["Madgwick β 0.01", "Madgwick β 0.033", "Madgwick β 0.1", "Complementary τ 0.5 s", "Complementary τ 2 s", "Complementary τ 5 s"];
const MET = {
  cad: { name: "Cadence", unit: "spm", d: 0 }, stride: { name: "Stride time", unit: "ms", d: 0 }, stance: { name: "Ground contact", unit: "ms", d: 0 },
  duty: { name: "Duty factor", unit: "", d: 3 }, land: { name: "Landing angle", unit: "°", d: 1 }, drop: { name: "Pelvic drop", unit: "°", d: 1 },
  imufsr: { name: "IMU − FSR contact", unit: "ms", d: 0 }, pace: { name: "Pace", unit: "min/km", d: 2 }, hr: { name: "Heart rate", unit: "bpm", d: 0 },
};
let dash = { leg: "both", act: "run", smooth: 9, outliers: true, filter: 4, t0: null, t1: null, metric: "cad", sx: "cad", sy: "land", sym: "stance" };
// --- statistics
const ST = {
  vals: (a) => a.filter((v) => num(v) !== null),
  mean: (a) => { a = ST.vals(a); return a.length ? a.reduce((s, v) => s + v, 0) / a.length : null; },
  sd: (a) => { a = ST.vals(a); if (a.length < 2) return null; const m = ST.mean(a); return Math.sqrt(a.reduce((s, v) => s + (v - m) ** 2, 0) / (a.length - 1)); },
  q: (a, p) => { a = ST.vals(a).sort((x, y) => x - y); if (!a.length) return null; const i = (a.length - 1) * p, lo = Math.floor(i); return a.at(lo) + (a.at(Math.min(lo + 1, a.length - 1)) - a.at(lo)) * (i - lo); },
  med: (a) => ST.q(a, 0.5),
  ncdf: (z) => { const t = 1 / (1 + 0.2316419 * Math.abs(z)), d = 0.3989423 * Math.exp(-z * z / 2); const p = d * t * (0.3193815 + t * (-0.3565638 + t * (1.781478 + t * (-1.821256 + t * 1.330274)))); return z > 0 ? 1 - p : p; },
  mwu: (a, b) => {   // Mann-Whitney U, normal approximation with tie correction; two-sided p
    a = ST.vals(a); b = ST.vals(b); const n1 = a.length, n2 = b.length; if (n1 < 3 || n2 < 3) return null;
    const all = a.map((v) => [v, 0]).concat(b.map((v) => [v, 1])).sort((x, y) => x[0] - y[0]);
    const rk = new Array(all.length); let tie = 0;
    for (let i = 0; i < all.length;) { let j = i; while (j + 1 < all.length && all.at(j + 1)[0] === all.at(i)[0]) j++; const r = (i + j) / 2 + 1, t = j - i + 1; tie += t ** 3 - t; for (let k = i; k <= j; k++) rk[k] = r; i = j + 1; }
    const R1 = all.reduce((s, v, i) => s + (v[1] === 0 ? rk.at(i) : 0), 0), U = R1 - n1 * (n1 + 1) / 2, N = n1 + n2;
    const sdU = Math.sqrt(n1 * n2 / 12 * ((N + 1) - tie / (N * (N - 1)))); const z = (U - n1 * n2 / 2) / sdU;
    return { U, z, p: 2 * (1 - ST.ncdf(Math.abs(z))) };
  },
  d: (a, b) => { const s1 = ST.sd(a), s2 = ST.sd(b); if (!s1 || !s2) return null; return (ST.mean(b) - ST.mean(a)) / Math.sqrt((s1 * s1 + s2 * s2) / 2); },
  reg: (x, y) => {   // OLS + Pearson r; p from Fisher z (normal approximation)
    const pts = x.map((v, i) => [v, y.at(i)]).filter(([a, b]) => num(a) !== null && num(b) !== null); const n = pts.length; if (n < 5) return null;
    const mx = pts.reduce((s, p) => s + p[0], 0) / n, my = pts.reduce((s, p) => s + p[1], 0) / n;
    let sxx = 0, syy = 0, sxy = 0; for (const [a, b] of pts) { sxx += (a - mx) ** 2; syy += (b - my) ** 2; sxy += (a - mx) * (b - my); }
    if (!sxx || !syy) return null; const r = sxy / Math.sqrt(sxx * syy), slope = sxy / sxx;
    const z = 0.5 * Math.log((1 + Math.min(r, 0.999999)) / (1 - Math.max(r, -0.999999))) * Math.sqrt(n - 3);
    return { n, r, slope, icpt: my - slope * mx, p: 2 * (1 - ST.ncdf(Math.abs(z))) };
  },
  dfa: (x) => {      // detrended fluctuation analysis of a stride-interval series: alpha ~0.5 random, ~0.75 healthy long-range correlation, ~1 1/f
    x = ST.vals(x); const N = x.length; if (N < 64) return null; const m = ST.mean(x); let c = 0; const y = x.map((v) => (c += v - m));
    const ns = []; for (let n = 4; n <= Math.floor(N / 4); n = Math.max(n + 1, Math.round(n * 1.25))) ns.push(n);
    const lx = [], ly = [];
    for (const n of ns) {
      const boxes = Math.floor(N / n); let f = 0;
      for (let b = 0; b < boxes; b++) {
        const seg = y.slice(b * n, b * n + n), ti = (n - 1) / 2, sm = seg.reduce((a, v) => a + v, 0) / n;   // least-squares line per box
        let sxy = 0, sxx = 0; seg.forEach((v, i) => { sxy += (i - ti) * (v - sm); sxx += (i - ti) ** 2; }); const k = sxy / sxx;
        f += seg.reduce((a, v, i) => a + (v - (sm + k * (i - ti))) ** 2, 0);
      }
      lx.push(Math.log10(n)); ly.push(Math.log10(Math.sqrt(f / (boxes * n))));
    }
    const rr = ST.reg(lx, ly); return rr ? { alpha: rr.slope, r: rr.r, scales: ns.length, n: N } : null;
  },
  rollMed: (a, k) => { if (k <= 1) return a.slice(); const h = Math.floor(k / 2); return a.map((_, i) => ST.med(a.slice(Math.max(0, i - h), i + h + 1))); },
};
const fmt = (v, d = 1) => (num(v) === null ? "–" : v.toFixed(d));
const pfmt = (p) => (p === null || p === undefined ? "–" : p < 0.001 ? "<0.001" : p.toFixed(3));

// Flatten a run's per-leg stride columns into row objects, using the selected orientation filter's columns.
function strideRows(r) {
  const out = [];
  for (const leg of ["L", "R"]) {
    const S = r.strides?.[leg]; if (!S) continue;
    const n = len(S.t), col = (k) => arr(S[k], n), fi = dash.filter;
    const t = col("t"), act = col("act"), C = { cad: col("cad"), stride: col("stride"), stance: col("stance"), duty: col("duty"),
      land: col(`land${fi}`), drop: col(`drop${fi}`), imufsr: col("imufsr"), pace: col("pace"), hr: col("hr") };
    for (let i = 0; i < n; i++) { const o = { leg, t: t.at(i) / 60, act: act.at(i) }; for (const k of Object.keys(C)) o[k] = C[k].at(i); out.push(o); }
  }
  return out;
}
// Apply the dashboard filters (leg, running only, time window, outlier rejection) to the stride rows.
function filtered(r) {
  let rows = strideRows(r).filter((o) => num(o.t) !== null);
  const tmax = Math.max(0, ...rows.map((o) => o.t));
  if (dash.leg !== "both") rows = rows.filter((o) => o.leg === dash.leg);
  if (dash.act === "run") rows = rows.filter((o) => o.act === 1);
  const t0 = dash.t0 ?? 0, t1 = dash.t1 ?? tmax;
  rows = rows.filter((o) => o.t >= t0 && o.t <= t1);
  let removed = 0;
  if (dash.outliers) for (const leg of ["L", "R"]) for (const k of Object.keys(MET)) {   // per leg and metric: |x − median| > 3.5 × 1.4826 × MAD
    const g = rows.filter((o) => o.leg === leg), v = g.map((o) => o[k]), m = ST.med(v); if (m === null) continue;
    const mad = 1.4826 * ST.med(v.filter((x) => num(x) !== null).map((x) => Math.abs(x - m))); if (!mad) continue;
    for (const o of g) if (num(o[k]) !== null && Math.abs(o[k] - m) > 3.5 * mad) { o[k] = null; removed++; }
  }
  return { rows, removed, tmax };
}
const legsIn = (rows) => ["L", "R"].filter((l) => rows.some((o) => o.leg === l));
const legName = (l) => (l === "L" ? "left" : "right"), legCol = (l) => (l === "L" ? CL : CR);

// Segmented control HTML for a dashboard filter.
function seg(id, opts, cur) { return `<div class="seg mini" data-dash="${id}">${opts.map(([v, t]) => `<button data-v="${v}" class="${String(cur) === String(v) ? "on" : ""}">${t}</button>`).join("")}</div>`; }
// Metric drop-down HTML for a dashboard panel.
function metricSel(id, cur, keys) { return `<select class="select mini" data-dashsel="${id}">${keys.map((k) => `<option value="${k}" ${k === cur ? "selected" : ""}>${MET[k].name}</option>`).join("")}</select>`; }

// Run dashboard: every panel is computed here from the filtered stride rows.
function renderDetail() {
  const r = runs[detailSid];
  const el = $("detail");
  document.body.classList.toggle("wide", currentView === "detail");
  if (!r) { el.innerHTML = `<div class="card muted">Loading run ${esc(detailSid)}…</div>`; return; }
  if (!r.strides) { renderDetailBasic(r); return; }        // runs published before the dashboard existed
  const { rows, removed, tmax } = filtered(r);
  const legs = legsIn(rows);
  const WW = window.innerWidth < 700 ? 420 : 900;     // wide charts: keep text readable on a phone
  const present = Object.keys(MET).filter((k) => rows.some((o) => num(o[k]) !== null));
  const byLeg = (k) => Object.fromEntries(legs.map((l) => [l, rows.filter((o) => o.leg === l)]));
  const M = assess(r), ins = insights(r), c = r.context || {}, sys = r.system || {};

  // 1. metric through the run: raw strides + rolling median
  const met = present.includes(dash.metric) ? dash.metric : present[0];
  const tsSeries = [];
  for (const l of legs) {
    const g = rows.filter((o) => o.leg === l);
    tsSeries.push({ x: g.map((o) => o.t), y: g.map((o) => o[met]), color: legCol(l), dots: true, r: 1.6, op: 0.35 });
    tsSeries.push({ x: g.map((o) => o.t), y: ST.rollMed(g.map((o) => o[met]), dash.smooth), color: legCol(l) });
  }
  const allv = rows.map((o) => o[met]);
  const ts = lineChart({ x: [], series: tsSeries, height: 230, width: WW, yfmt: (v) => v.toFixed(MET[met].d ? 1 : 0),
    hlines: [{ y: ST.med(allv) ?? 0, dash: true, color: "#9a9a9a", label: `median ${fmt(ST.med(allv), MET[met].d)}` }] });

  // 2. distribution per leg
  const hist = (() => {
    const vals = ST.vals(allv); if (vals.length < 5) return '<p class="muted small">Not enough strides.</p>';
    const lo = ST.q(vals, 0.01), hi = ST.q(vals, 0.99), nb = 24, w = (hi - lo) / nb || 1;
    const counts = Object.fromEntries(legs.map((l) => [l, new Array(nb).fill(0)]));
    for (const o of rows) { const v = o[met]; if (num(v) === null) continue; const b = Math.min(nb - 1, Math.max(0, Math.floor((v - lo) / w))); counts[o.leg][b]++; }
    const mx = Math.max(1, ...legs.flatMap((l) => counts[l])), W = 340, H = 150, P = 26, bw = (W - P - 8) / nb;
    let g = `<line x1="${P}" x2="${W - 8}" y1="${H - 18}" y2="${H - 18}" stroke="#ccc"/>`;
    legs.forEach((l, li) => counts[l].forEach((n, i) => { const h = (H - 30) * n / mx; g += `<rect x="${P + i * bw + (legs.length > 1 ? li * bw / 2 : 0)}" y="${H - 18 - h}" width="${bw / legs.length - 1}" height="${h}" fill="${legCol(l)}" opacity=".85"><title>${legName(l)} ${fmt(lo + i * w, MET[met].d)}–${fmt(lo + (i + 1) * w, MET[met].d)}: ${n}</title></rect>`; }));
    for (let i = 0; i <= 4; i++) { const v = lo + (hi - lo) * i / 4; g += `<text x="${P + (W - P - 8) * i / 4}" y="${H - 4}" text-anchor="middle">${fmt(v, MET[met].d)}</text>`; }
    return `<svg class="chart" viewBox="0 0 ${W} ${H}">${g}</svg>`;
  })();
  const statRow = (l) => { const v = byLeg()[l].map((o) => o[met]); const m = ST.mean(v), s = ST.sd(v);
    return `<tr><td>${legName(l)}</td><td>${ST.vals(v).length}</td><td>${fmt(m, MET[met].d)}</td><td>${fmt(s, MET[met].d)}</td><td>${fmt(ST.med(v), MET[met].d)}</td><td>${fmt(ST.q(v, .25), MET[met].d)}–${fmt(ST.q(v, .75), MET[met].d)}</td><td>${m && s ? fmt(100 * s / Math.abs(m), 1) : "–"}</td></tr>`; };

  // 3. fatigue: first vs last 20 % of the selected strides, and the linear trend
  const fat = ["cad", "stride", "stance", "duty", "land", "drop"].filter((k) => present.includes(k)).flatMap((k) => legs.map((l) => {
    const g = byLeg()[l].filter((o) => num(o[k]) !== null); if (g.length < 15) return "";
    const n5 = Math.max(3, Math.floor(g.length / 5)), A = g.slice(0, n5).map((o) => o[k]), B = g.slice(-n5).map((o) => o[k]);
    const mw = ST.mwu(A, B), d = ST.d(A, B), rg = ST.reg(g.map((o) => o.t), g.map((o) => o[k]));
    const sig = mw && mw.p < 0.05;
    return `<tr class="${sig ? "sig" : ""}"><td>${MET[k].name}${legs.length > 1 ? ` <span class="muted">${l}</span>` : ""}</td><td>${fmt(ST.mean(A), MET[k].d)}</td><td>${fmt(ST.mean(B), MET[k].d)}</td>
      <td>${fmt(ST.mean(B) - ST.mean(A), MET[k].d)}</td><td>${fmt(d, 2)}</td><td>${pfmt(mw?.p)}</td><td>${rg ? fmt(rg.slope, MET[k].d ? 2 : 1) : "–"}</td><td>${rg ? fmt(rg.r, 2) : "–"}</td></tr>`;
  })).join("");

  // 4. left vs right: symmetry index per 30 s window
  const symK = present.includes(dash.sym) ? dash.sym : "stance";
  let symHtml = '<p class="muted small">Needs both legs: run 1 has the left leg only (the right shin\'s flash was full).</p>';
  if (legs.length === 2) {
    const bins = []; for (let b = 0; b < tmax; b += 0.5) {
      const Lv = ST.med(rows.filter((o) => o.leg === "L" && o.t >= b && o.t < b + 0.5).map((o) => o[symK])), Rv = ST.med(rows.filter((o) => o.leg === "R" && o.t >= b && o.t < b + 0.5).map((o) => o[symK]));
      bins.push([b + 0.25, Lv !== null && Rv !== null && Math.abs(Lv) + Math.abs(Rv) ? 200 * (Rv - Lv) / (Math.abs(Lv) + Math.abs(Rv)) : null]);
    }
    const all = ST.vals(bins.map((b) => b[1]));
    symHtml = lineChart({ width: 480, x: bins.map((b) => b[0]), series: [{ y: bins.map((b) => b[1]), color: CA }, { y: bins.map((b) => b[1]), color: CA, dots: true, r: 2.5, op: 1 }], height: 150,
      hlines: [{ y: 0, color: "#bbb" }, { y: targets.sym, dash: true, color: "#d9a441", label: `+${targets.sym}%` }, { y: -targets.sym, dash: true, color: "#d9a441", label: `−${targets.sym}%` }], yfmt: (v) => v.toFixed(0) }) +
      `<p class="small muted">Median SI ${fmt(ST.med(all), 1)} % (right − left). ${all.filter((v) => Math.abs(v) > targets.sym).length} of ${all.length} windows beyond ±${targets.sym} %.</p>`;
  }

  // 5. correlation matrix
  const ck = present.filter((k) => !(k === "stride" && present.includes("cad")));
  const corr = (() => {
    if (ck.length < 2 || rows.length < 10) return '<p class="muted small">Not enough data.</p>';
    const cell = 46, P = 92, W = P + cell * ck.length + 6, H = P + cell * ck.length - 50;
    let g = "";
    ck.forEach((a, i) => { g += `<text x="${P - 6}" y="${P - 50 + i * cell + cell / 2 + 4}" text-anchor="end">${MET[a].name}</text><text x="${P + i * cell + cell / 2}" y="${P - 58}" text-anchor="middle">${MET[a].name.split(" ")[0]}</text>`;
      ck.forEach((b, j) => { const rr = i === j ? { r: 1, p: 0 } : ST.reg(rows.map((o) => o[a]), rows.map((o) => o[b])); const v = rr ? rr.r : null;
        const col = v === null ? "#eee" : v > 0 ? `rgba(17,17,17,${Math.abs(v) * 0.85})` : `rgba(194,65,58,${Math.abs(v) * 0.85})`;
        g += `<rect x="${P + j * cell}" y="${P - 50 + i * cell}" width="${cell - 3}" height="${cell - 3}" rx="6" fill="${col}"><title>${MET[a].name} vs ${MET[b].name}: r = ${fmt(v, 2)}${rr && i !== j ? `, p ${pfmt(rr.p)}, n ${rr.n}` : ""}</title></rect>
          <text x="${P + j * cell + cell / 2 - 1}" y="${P - 50 + i * cell + cell / 2 + 3}" text-anchor="middle" style="fill:${v !== null && Math.abs(v) > 0.5 ? "#fff" : "#555"}">${v === null ? "" : v.toFixed(2)}</text>`; }); });
    return `<svg class="chart" viewBox="0 0 ${W} ${H}">${g}</svg>`;
  })();

  // 6. scatter explorer with regression
  const sx = present.includes(dash.sx) ? dash.sx : present[0], sy = present.includes(dash.sy) ? dash.sy : present[1] || present[0];
  const rgAll = ST.reg(rows.map((o) => o[sx]), rows.map((o) => o[sy]));
  const scSeries = legs.map((l) => { const g = byLeg()[l]; return { x: g.map((o) => o[sx]), y: g.map((o) => o[sy]), color: legCol(l), dots: true, r: 2, op: 0.55 }; });
  if (rgAll) { const xs = ST.vals(rows.map((o) => o[sx])), a = Math.min(...xs), b = Math.max(...xs); scSeries.push({ x: [a, b], y: [rgAll.icpt + rgAll.slope * a, rgAll.icpt + rgAll.slope * b], color: "#111" }); }
  const scatter = lineChart({ x: [], series: scSeries, height: 260, width: 480, xlab: MET[sx].unit, yfmt: (v) => v.toFixed(MET[sy].d ? 1 : 0) });

  // 7. stride variability: CV and DFA alpha of stride intervals
  const varRows = legs.map((l) => { const g = byLeg()[l].map((o) => o.stride), dfa = ST.dfa(g), m = ST.mean(g), s = ST.sd(g);
    return `<tr><td>${legName(l)}</td><td>${ST.vals(g).length}</td><td>${m && s ? fmt(100 * s / m, 1) : "–"}</td><td>${dfa ? fmt(dfa.alpha, 2) : "n < 64"}</td><td>${dfa ? fmt(dfa.r, 3) : "–"}</td></tr>`; }).join("");

  // 8. orientation filters compared on this run (stride-to-stride jitter of the landing angle and pelvic drop)
  const jit = (k) => FILTER_NAMES.map((nm, fi) => { const v = []; for (const l of legs) { const S = r.strides[l], n = len(S.t), a = arr(S[`${k}${fi}`], n), act = arr(S.act, n);
      const g = a.filter((_, i) => dash.act !== "run" || act.at(i) === 1); for (let i = 1; i < g.length; i++) if (num(g.at(i)) !== null && num(g.at(i - 1)) !== null) v.push(Math.abs(g.at(i) - g.at(i - 1))); }
    return { nm, fi, v: ST.med(v) }; });
  const bars = (list, unit) => { const mx = Math.max(...list.map((b) => b.v || 0)) || 1, W = 340, rowH = 22;
    return `<svg class="chart" viewBox="0 0 ${W} ${list.length * rowH + 6}">${list.map((b, i) => `<text x="0" y="${i * rowH + 15}">${b.nm}</text>
      <rect x="140" y="${i * rowH + 4}" width="${(W - 190) * (b.v || 0) / mx}" height="14" rx="4" fill="${b.fi === dash.filter ? "#111" : "#c9c9c9"}"/>
      <text x="${145 + (W - 190) * (b.v || 0) / mx}" y="${i * rowH + 15}">${fmt(b.v, 2)}${unit}</text>`).join("")}</svg>`; };
  const jl = jit("land").filter((b) => b.v !== null), jd = jit("drop").filter((b) => b.v !== null);

  // 9. raw signal window
  let rawHtml = '<p class="muted small">No raw window in this run file (re-publish with the current publish_run.py).</p>';
  if (r.raw) {
    const R = r.raw, n1 = len(R.t), n2 = len(R.ht), t = arr(R.t, n1), ic = arr(R.ic, len(R.ic)), to = arr(R.to, len(R.to));
    const th = (f) => R.lo + f * (R.hi - R.lo);
    rawHtml = (R.demo_note ? `<p class="small muted">Demo: ${esc(R.demo_note)}.</p>` : R.synthetic ? '<p class="small muted">Demo: synthetic waveforms.</p>' : "") + `<div class="small muted">FSR (${legName(R.leg)} foot): firmware v1 thresholds dashed, v2 solid; contacts marked</div>` +
      lineChart({ x: t, series: [{ y: arr(R.fsr, n1), color: "#111" }], height: 170, width: WW, xlab: "s", vlines: ic, ylim: [0, 4300],
        hlines: [{ y: th(R.v1[0]), dash: true, color: "#c2413a", label: "v1 on" }, { y: th(R.v1[1]), dash: true, color: "#e5a0a0" }, { y: th(R.v2[0]), color: "#111", label: "v2 on" }, { y: th(R.v2[1]), color: "#999" }] }) +
      `<div class="small muted">Shank angular rate (${R.gyro_axis}, °/s)</div>` + lineChart({ x: t, series: [{ y: arr(R.gyro, n1), color: CL }], height: 150, width: WW, xlab: "s", vlines: ic }) +
      `<div class="small muted">Pelvis acceleration |a| (g)</div>` + lineChart({ x: arr(R.ht, n2), series: [{ y: arr(R.hacc, n2), color: CR }], height: 140, width: WW, xlab: "s", vlines: ic, yfmt: (v) => v.toFixed(1) });
  }

  const cdet = r.contact_detection || {};
  el.innerHTML = `
    ${isDemo(r) ? EMU_BANNER(r) : ""}
    <div class="card"><h2 class="flex">${isDemo(r) ? demoName(r) + ' <span class="pill">DEMO</span>' : fmtWhen(r.start_utc) || esc(r.sid)} <span class="muted small">${esc(r.sid)}</span></h2>${statsGrid(r, false)}</div>
    <div class="dash">
      <div class="card"><h2>What we noticed</h2>${ins.map((i) => `<div class="insight"><span class="ic">${i.ic}</span><span><b>${esc(i.title)}</b>${esc(i.text)}</span></div>`).join("")}</div>
      <div class="card"><h2>Form vs targets</h2>${M.map((m) => `<div class="metric"><div class="top"><span>${m.name} ${m.level !== "info" ? `<span class="pill ${m.level}">${{ good: "good", watch: "watch", high: "work on" }[m.level]}</span>` : ""}</span>
        <span class="val">${m.val}<small class="muted"> ${m.unit}</small></span></div>${m.lr && m.lr.some((v) => v !== null) ? `<div class="lr">left ${f1(m.lr[0])} · right ${f1(m.lr[1])}</div>` : ""}</div>`).join("")}</div>
    </div>

    <div class="card filterbar">
      <div class="fb"><span>Leg</span>${seg("leg", [["both", "Both"], ["L", "Left"], ["R", "Right"]], dash.leg)}</div>
      <div class="fb"><span>Strides</span>${seg("act", [["run", "Running"], ["all", "All"]], dash.act)}</div>
      <div class="fb"><span>Smoothing</span>${seg("smooth", [[1, "None"], [5, "5"], [9, "9"], [21, "21"]], dash.smooth)}</div>
      <div class="fb"><span>Outliers</span>${seg("outliers", [["true", "Remove"], ["false", "Keep"]], dash.outliers)}</div>
      <div class="fb"><span>Orientation filter</span><select class="select mini" data-dashsel="filter">${FILTER_NAMES.map((n, i) => `<option value="${i}" ${i === dash.filter ? "selected" : ""}>${n}</option>`).join("")}</select></div>
      <div class="fb"><span>Window (min)</span><span class="row"><input type="number" class="num" step="0.5" min="0" id="dT0" value="${dash.t0 ?? 0}"> – <input type="number" class="num" step="0.5" min="0" id="dT1" value="${fmt(dash.t1 ?? tmax, 1)}"></span></div>
      <div class="fb info small muted">${rows.length} strides · ${removed} values rejected as outliers (> 3.5 robust SD) <button id="dReset" class="link">reset</button> <button id="dCsv" class="link">export CSV</button></div>
    </div>

    <div class="dash">
      <div class="card wide"><h2 class="flex">Through the run ${metricSel("metric", met, present)}</h2>${ts}
        ${legend([...legs.map((l) => [legCol(l), `${legName(l)}: strides (dots), rolling median of ${dash.smooth} (line)`])])}</div>
      <div class="card"><h2 class="flex">Distribution <span class="muted small">${MET[met].name}</span></h2>${hist}
        <table class="tbl"><tr><th>Leg</th><th>n</th><th>mean</th><th>SD</th><th>median</th><th>IQR</th><th>CV %</th></tr>${legs.map(statRow).join("")}</table></div>
      <div class="card"><h2 class="flex">Left vs right ${metricSel("sym", symK, present.filter((k) => !["pace", "hr"].includes(k)))}</h2>${symHtml}</div>
      <div class="card wide"><h2>Fatigue: first vs last 20 % of strides</h2>
        <table class="tbl"><tr><th>Metric</th><th>first 20 %</th><th>last 20 %</th><th>Δ</th><th>Cohen's d</th><th>Mann–Whitney p</th><th>slope /min</th><th>r (trend)</th></tr>${fat}</table>
        <p class="small muted">Rows in bold differ at p < 0.05. Mann–Whitney U (normal approximation, tie-corrected); slope = least-squares trend over the selected window.</p></div>
      <div class="card"><h2 class="flex">Relationship ${metricSel("sx", sx, present)} ${metricSel("sy", sy, present)}</h2>${scatter}
        <p class="small muted">${rgAll ? `r = ${fmt(rgAll.r, 2)}, p ${pfmt(rgAll.p)}, n = ${rgAll.n}; slope ${fmt(rgAll.slope, 3)} ${MET[sy].unit} per ${MET[sx].unit}` : "Not enough paired strides."}</p></div>
      <div class="card"><h2>Correlation matrix</h2>${corr}<p class="small muted">Pearson r between per-stride metrics after the filters above. Black = positive, red = negative.</p></div>
      <div class="card"><h2>Stride-time variability</h2>
        <table class="tbl"><tr><th>Leg</th><th>strides</th><th>CV %</th><th>DFA α</th><th>fit r</th></tr>${varRows}</table>
        <p class="small muted">DFA α of the stride-interval series: about 0.5 = uncorrelated, 0.75–1.0 = the long-range correlation of healthy gait; it falls towards 0.5 with fatigue or a forced pace. Needs ≥ 64 strides.</p></div>
      <div class="card"><h2>Orientation filters on this run</h2><div class="small muted">Stride-to-stride jitter of the landing angle (median |Δ|)</div>${bars(jl, "°")}
        <div class="small muted">… and of the pelvic drop</div>${bars(jd, "°")}<p class="small muted">Lower jitter = less filter noise. The selected filter (black) is used in every panel.</p></div>
      <div class="card wide"><h2>Raw signals, steady running</h2>${rawHtml}</div>
      <div class="card"><h2>Contact detection</h2><table class="tbl"><tr><th>Leg</th><th>method</th><th>strides</th><th>stance ms</th><th>duty</th></tr>
        ${Object.entries(cdet).flatMap(([l, d]) => ["firmware_v1", "offline_v2"].map((k) => d[k] ? `<tr><td>${l}</td><td>${k.replace("_", " ")}${d.used === k ? " (used)" : ""}</td><td>${d[k].n}</td><td>${d[k].stance_ms}</td><td>${d[k].duty_factor}</td></tr>` : "")).join("")}</table></div>
      <div class="card"><h2>Data quality</h2><div class="kv small">
        <span>Sensors</span><span>pelvis IMU 104 Hz · shin IMUs + FSR 208 Hz${num(r.headline?.step_width_cm) !== null ? " · magnetometer 100 Hz" : ""}</span>
        ${Object.entries(sys.sync_fit || {}).map(([l, s]) => `<span>Clock sync ${l}</span><span>${s.beacons} beacons · drift ${s.drift_ppm} ppm · delay median ${s.res_ms_median} ms, p95 ${s.res_ms_p95} ms · fit ≤ ${s.half_split_max_disagreement_ms} ms</span>`).join("")}
        ${Object.entries(sys.gaps || {}).map(([k, g]) => `<span>Samples ${esc(k)}</span><span>${g.missing_pct} % missing (${g.gaps} flash-write gaps, median ${g.median_gap_ms} ms, interpolated)</span>`).join("")}
        ${Object.entries(sys.activity_counts || {}).map(([l, a]) => `<span>Strides ${l}</span><span>${a.run ?? 0} running · ${a.walk ?? 0} walking/other</span>`).join("")}
        <span>Analysed</span><span>${r.analysed_at ? new Date(r.analysed_at).toLocaleString() : "–"}${r.pipeline ? ` · ${r.pipeline.seconds} s in the cloud` : ""}</span></div></div>
    </div>
    <div class="dash">
      <div class="card"><h2>Conditions</h2><div class="stats">
        ${num(c.sleep_h) !== null ? `<div class="stat"><div class="v">${c.sleep_h}<small>h</small></div><div class="k">sleep</div></div>` : ""}
        ${num(c.hrv_ms) !== null ? `<div class="stat"><div class="v">${c.hrv_ms}<small>ms</small></div><div class="k">HRV · 28-d ${c.hrv_ms_28d ?? "–"}</div></div>` : ""}
        ${num(c.hr_bpm) !== null ? `<div class="stat"><div class="v">${c.hr_bpm}<small>bpm</small></div><div class="k">run HR</div></div>` : ""}
        ${c.weather && num(c.weather.temp_c) !== null ? `<div class="stat"><div class="v">${Math.round(c.weather.temp_c)}<small>°C</small></div><div class="k">wind ${Math.round(c.weather.wind_kmh ?? 0)} km/h</div></div>` : ""}
      </div>${!Object.keys(c).length ? '<p class="muted small">No Google Health or weather data attached to this run.</p>' : ""}</div>
      <div class="card"><h2>Notes</h2>
        <div class="row wrap"><label class="small">Effort (1–10) <input id="uRpe" type="number" min="1" max="10" class="num" value="${esc(r.user?.rpe ?? "")}"></label>
        <label class="small"><input id="uPain" type="checkbox" ${r.user?.pain ? "checked" : ""}> niggle or pain</label></div>
        <input id="uNote" class="select" placeholder="Route, shoes, how it felt…" value="${esc(r.user?.note ?? "")}">
        <button id="uSave">Save</button> <span id="uMsg" class="muted small"></span></div>
    </div>`;

  // wiring
  for (const sg of el.querySelectorAll("[data-dash]")) for (const b of sg.querySelectorAll("button")) b.onclick = () => {
    const k = sg.dataset.dash, v = b.dataset.v; dash[k] = k === "smooth" ? Number(v) : k === "outliers" ? v === "true" : v; renderDetail(); };
  for (const s of el.querySelectorAll("[data-dashsel]")) s.onchange = () => { const k = s.dataset.dashsel; dash[k] = k === "filter" ? Number(s.value) : s.value; renderDetail(); };
  $("dT0").onchange = () => { dash.t0 = Number($("dT0").value) || 0; renderDetail(); };
  $("dT1").onchange = () => { dash.t1 = Number($("dT1").value) || null; renderDetail(); };
  $("dReset").onclick = () => { dash = { ...dash, leg: "both", act: "run", smooth: 9, outliers: true, filter: 4, t0: null, t1: null }; renderDetail(); };
  $("dCsv").onclick = () => {
    const keys = ["leg", "t", "act", ...Object.keys(MET)];
    stDownload(`${r.sid}_strides_filtered.csv`, [keys.map((k) => (k === "t" ? "time_min" : k === "act" ? "running" : k)).join(",")].concat(rows.map((o) => keys.map((k) => (num(o[k]) !== null ? +o[k].toFixed(4) : o[k] ?? "")).join(","))).join("\n"));
  };
  $("uSave").onclick = async () => {
    const u = { rpe: $("uRpe").value ? Number($("uRpe").value) : null, pain: $("uPain").checked, note: $("uNote").value || "", at: Date.now() };
    try { await set(ref(rtdb, `runs/${r.sid}/user`), u); $("uMsg").textContent = "Saved"; } catch (e) { $("uMsg").textContent = permissionHint(e); }
  };
}

// Simpler report for runs published before the per-stride table existed.
function renderDetailBasic(r) {
  const el = $("detail");
  const S = r.series || {}; const n = len(S.t_min);
  const t = arr(S.t_min, n);
  const legs = ["L", "R"].filter((l) => S[l]);
  const ser = (key) => legs.map((l) => ({ y: arr(S[l][key], n), color: l === "L" ? CL : CR }));
  const lg = legend(legs.map((l) => [l === "L" ? CL : CR, l === "L" ? "left" : "right"]));
  const M = assess(r), ins = insights(r), c = r.context || {}, sys = r.system || {};
  const gauge = (m) => {
    if (!m.gauge) return "";
    const [a, b, g0, g1, v] = m.gauge; const pos = (x) => Math.max(0, Math.min(100, 100 * (x - a) / (b - a)));
    return `<div class="gauge" style="background:linear-gradient(90deg,#e6e6e6 0 ${pos(g0)}%,#bfe3cf ${pos(g0)}% ${pos(g1)}%,#e6e6e6 ${pos(g1)}%)"><i style="left:${pos(v)}%"></i></div>`;
  };
  const charts = [];
  if (legs.length) charts.push(["Cadence (spm)", lineChart({ x: t, series: ser("cadence"), band: [targets.cadence - 3, targets.cadence + 10] }) + lg]);
  if (legs.length) charts.push(["Ground contact (ms)", lineChart({ x: t, series: ser("stance") }) + lg]);
  if (legs.some((l) => arr(S[l].landing, n).some((v) => v !== null))) charts.push(["Shin angle at landing (°)", lineChart({ x: t, series: ser("landing"), yfmt: (v) => v.toFixed(0) }) + lg]);
  if (legs.some((l) => arr(S[l].pelvic_drop, n).some((v) => v !== null))) charts.push(["Pelvic drop (°)", lineChart({ x: t, series: ser("pelvic_drop"), band: [0, targets.drop - 1], yfmt: (v) => v.toFixed(1) }) + lg]);
  if (S.width) charts.push(["Step width (cm)", lineChart({ x: t, series: [{ y: arr(S.width, n), color: CA }], band: [targets.width + 1, 16] })]);
  if (S.pace) charts.push(["Pace (min/km)", lineChart({ x: t, series: [{ y: arr(S.pace, n), color: CA }], invert: true, yfmt: fmtPace })]);
  if (S.hr) charts.push(["Heart rate (bpm)", lineChart({ x: t, series: [{ y: arr(S.hr, n), color: "var(--R)" }] })]);
  const P = r.points || {};
  const pl = legs.filter((l) => P[l] && P[l].t);
  if (pl.length) charts.push(["Every stride: ground contact (ms)", lineChart({ x: [], series: pl.map((l) => { const m = len(P[l].t);
    return { x: arr(P[l].t, m), y: arr(P[l].stance, m), color: l === "L" ? CL : CR, dots: true }; }) }) + lg]);

  const lrRows = M.filter((m) => m.lr && m.lr.every((v) => v !== null));
  el.innerHTML = `
    <div class="card"><h2>${fmtWhen(r.start_utc) || esc(r.sid)} <span class="muted small">${r.headline?.strides ?? ""} running strides</span></h2>${statsGrid(r, false)}</div>
    <div class="card"><h2>What we noticed</h2>${ins.map((i) => `<div class="insight"><span class="ic">${i.ic}</span><span><b>${esc(i.title)}</b>${esc(i.text)}</span></div>`).join("")}</div>
    <div class="card"><h2>Form</h2>${M.map((m) => `<div class="metric"><div class="top"><span>${m.name} ${m.level !== "info" ? `<span class="pill ${m.level}">${{ good: "good", watch: "watch", high: "work on" }[m.level]}</span>` : ""}</span>
      <span class="val">${m.val}<small class="muted"> ${m.unit}</small></span></div>${gauge(m)}
      ${m.lr && m.lr.some((v) => v !== null) ? `<div class="lr">left ${f1(m.lr[0])} · right ${f1(m.lr[1])}</div>` : ""}<p>${esc(m.text)}</p></div>`).join("")}</div>
    ${charts.map(([h, svg]) => `<div class="card"><h2>${h}</h2>${svg}</div>`).join("")}
    ${lrRows.length ? `<div class="card"><h2>Left vs right</h2>${lrRows.map((m) => { const [a, b] = m.lr.map((v) => Math.abs(v ?? 0)); const s = a + b || 1;
      return `<div class="small">${m.name}: <span style="color:var(--L)">L ${f1(m.lr[0])}</span> · <span style="color:var(--R)">R ${f1(m.lr[1])}</span> ${m.unit}</div>
      <div class="lrbar"><div class="l" style="width:${100 * a / s}%"></div><div class="r" style="width:${100 * b / s}%;justify-self:start"></div></div>`; }).join("")}</div>` : ""}
    <div class="card"><h2>Conditions</h2><div class="stats">
      ${num(c.sleep_h) !== null ? `<div class="stat"><div class="v">${c.sleep_h}<small>h</small></div><div class="k">sleep</div></div>` : ""}
      ${num(c.hrv_ms) !== null ? `<div class="stat"><div class="v">${c.hrv_ms}<small>ms</small></div><div class="k">HRV · 28-d ${c.hrv_ms_28d ?? "–"}</div></div>` : ""}
      ${num(c.rhr_bpm) !== null ? `<div class="stat"><div class="v">${c.rhr_bpm}<small>bpm</small></div><div class="k">resting HR</div></div>` : ""}
      ${num(c.hr_bpm) !== null ? `<div class="stat"><div class="v">${c.hr_bpm}<small>bpm</small></div><div class="k">run HR</div></div>` : ""}
      ${c.weather && num(c.weather.temp_c) !== null ? `<div class="stat"><div class="v">${Math.round(c.weather.temp_c)}<small>°C</small></div><div class="k">feels ${Math.round(c.weather.feels_c ?? c.weather.temp_c)} · wind ${Math.round(c.weather.wind_kmh ?? 0)} km/h${c.weather.rain_mm ? " · rain" : ""}</div></div>` : ""}
    </div>${!Object.keys(c).length ? '<p class="muted small">No health or weather data was attached to this run (Settings › Health and weather data).</p>' : ""}</div>
    <div class="card"><h2>How you felt</h2>
      <div class="row wrap"><label class="small">Effort (1–10) <input id="uRpe" type="number" min="1" max="10" class="num" value="${esc(r.user?.rpe ?? "")}"></label>
      <label class="small"><input id="uPain" type="checkbox" ${r.user?.pain ? "checked" : ""}> niggle or pain</label></div>
      <input id="uNote" class="select" placeholder="Notes (route, shoes, how it felt…)" value="${esc(r.user?.note ?? "")}">
      <button id="uSave">Save</button> <span id="uMsg" class="muted small"></span></div>
    <div class="card"><details><summary><b>How this was measured</b></summary>
      <div class="kv small">
        <span>Session</span><span>${esc(r.sid)}</span>
        <span>Sensors</span><span>pelvis IMU 104 Hz · shin IMUs + FSR 208 Hz${num(r.headline?.step_width_cm) !== null ? " · magnetometer 100 Hz" : ""}</span>
        <span>Foot contacts</span><span>${esc(sys.detector || "–")}</span>
        <span>Orientation</span><span>complementary filter, τ = 2 s (lowest stride-to-stride jitter of 6 filters)</span>
        ${Object.entries(sys.sync_fit || {}).map(([l, s]) => `<span>Clock sync ${l}</span><span>${s.beacons} beacons · drift ${s.drift_ppm} ppm · fit error ≤ ${s.half_split_max_disagreement_ms} ms</span>`).join("")}
        ${Object.entries(sys.gaps || {}).map(([k, g]) => `<span>Samples ${esc(k)}</span><span>${g.missing_pct} % missing (${g.gaps} flash-write gaps, interpolated)</span>`).join("")}
        ${num(r.headline?.imu_fsr_ms) !== null ? `<span>IMU vs FSR contact</span><span>${f1(r.headline.imu_fsr_ms, 0)} ms</span>` : ""}
        ${Object.entries(r.system?.activity_counts || {}).map(([l, a]) => `<span>Strides ${l}</span><span>${a.run ?? 0} running · ${a.walk ?? 0} walking (excluded)</span>`).join("")}
        <span>Analysed</span><span>${r.analysed_at ? new Date(r.analysed_at).toLocaleString() : "–"}</span>
      </div></details></div>`;
  $("uSave").onclick = async () => {
    const u = { rpe: $("uRpe").value ? Number($("uRpe").value) : null, pain: $("uPain").checked, note: $("uNote").value || "" , at: Date.now() };
    try { await set(ref(rtdb, `runs/${r.sid}/user`), u); $("uMsg").textContent = "Saved"; } catch (e) { $("uMsg").textContent = permissionHint(e); }
  };
}

// ==================================================================== TRENDS
function renderTrends() {
  const list = runList().slice().reverse().concat(trendsDemo ? emuList() : []);
  const el = $("trends");
  const demoToggle = emuList().length ? `<label class="small muted demotoggle"><input type="checkbox" id="trDemo" ${trendsDemo ? "checked" : ""}> Include demo runs</label>` : "";
  const wireDemo = () => { const c = $("trDemo"); if (c) c.onchange = () => { trendsDemo = c.checked; renderTrends(); }; };
  if (list.length < 2) { el.innerHTML = demoToggle + `<div class="card empty"><h2>Trends need two or more runs</h2><p class="muted small">You have ${list.length}. Each synced run adds a point: cadence, landing angle, pelvic drop and step width over time, and how they move with sleep, HRV and temperature.</p></div>`; wireDemo(); return; }
  const x = list.map((_, i) => i + 1);
  const dates = list.map((r) => isDemo(r) ? "demo" : new Date(r.start_utc || 0).toLocaleDateString(undefined, { day: "numeric", month: "short" }));
  const mk = (key, name, unit, band) => {
    const y = list.map((r) => num(r.headline?.[key]));
    if (y.every((v) => v === null)) return "";
    return `<div class="card"><h2 class="flex">${name} <span class="muted small">${unit}</span></h2>${lineChart({ x, series: [{ y, color: CA }, { y, color: CA, dots: true, r: 3, op: 1 }], band,
      xticks: x.filter((_, i) => x.length <= 6 || i % Math.ceil(x.length / 6) === 0 || i === x.length - 1).map((v) => [v, dates[v - 1]]) })}</div>`;
  };
  // context relationships
  const rel = (ck, cname, mk2, mname) => {
    const pts = list.map((r) => [num(ck(r)), num(r.headline?.[mk2])]).filter(([a, b]) => a !== null && b !== null);
    if (pts.length < 3) return "";
    const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
    const order = xs.map((v, i) => i).sort((a, b) => xs[a] - xs[b]);
    const mx = xs.reduce((a, b) => a + b) / xs.length, my = ys.reduce((a, b) => a + b) / ys.length;
    const cov = xs.reduce((s, v, i) => s + (v - mx) * (ys[i] - my), 0), vx = xs.reduce((s, v) => s + (v - mx) ** 2, 0), vy = ys.reduce((s, v) => s + (v - my) ** 2, 0);
    const rr = vx && vy ? cov / Math.sqrt(vx * vy) : 0;
    return `<div class="card"><h2 class="flex">${mname} vs ${cname} <span class="pill">r = ${rr.toFixed(2)}, n = ${pts.length}</span></h2>
      ${lineChart({ x: order.map((i) => xs[i]), series: [{ y: order.map((i) => ys[i]), color: CA, dots: true, r: 3.5, op: 1 }], xlab: "" })}
      <p class="muted small">${pts.length < 8 ? "Few runs so far: treat this as a first look, not a finding." : ""}</p></div>`;
  };
  el.innerHTML = demoToggle + mk("cadence_spm", "Cadence", "spm", [targets.cadence - 3, targets.cadence + 10]) + mk("landing_angle_deg", "Shin angle at landing", "°") +
    mk("pelvic_drop_deg", "Pelvic drop", "°", [0, targets.drop - 1]) + mk("step_width_cm", "Step width", "cm", [targets.width + 1, 16]) + mk("stance_ms", "Ground contact", "ms") +
    rel((r) => r.context?.sleep_h, "sleep (h)", "pelvic_drop_deg", "Pelvic drop") + rel((r) => r.context?.hrv_ms, "HRV (ms)", "landing_angle_deg", "Landing angle") +
    rel((r) => r.context?.weather?.temp_c, "temperature (°C)", "cadence_spm", "Cadence") + rel((r) => r.context?.pace_min_km, "pace (min/km)", "landing_angle_deg", "Landing angle");
  wireDemo();
}

// ==================================================================== LAB: data import + run admin
$("fileRun").onchange = async (e) => {
  const msg = $("importMsg"); msg.textContent = "";
  for (const f of e.target.files) {
    try {
      const raw = JSON.parse(await f.text());
      // a single run.json, or a bundle {sid: run, ...} such as demo_runs.json
      const list = raw.sid ? [raw] : Object.values(raw).filter((o) => o && o.sid && o.headline);
      if (!list.length) throw new Error("not a Stride run.json");
      for (const obj of list) {
        if (runs[obj.sid]?.user) obj.user = runs[obj.sid].user;      // keep the runner's notes
        await set(ref(rtdb, "runs/" + obj.sid), obj);
        msg.textContent += `Imported ${obj.sid}${isDemo(obj) ? " (demo)" : ""}. `;
      }
    } catch (err) { msg.textContent += `${f.name}: ${permissionHint(err)} `; }
  }
  e.target.value = "";
};
// Lab > Data: list of runs with delete buttons (demo runs labelled).
function renderRunAdmin() {
  const el = $("runAdmin"); if (!el) return;
  const list = runList().concat(emuList());
  el.innerHTML = list.length ? `<table class="tbl"><tr><th>Session</th><th>Strides</th><th>Analysed</th><th></th></tr>${list.map((r) =>
    `<tr><td>${esc(r.sid)}${isDemo(r) ? ' <span class="pill">DEMO</span>' : ""}</td><td>${r.headline?.strides ?? "–"}</td><td>${r.analysed_at ? new Date(r.analysed_at).toLocaleString() : "–"}</td><td><button data-del="${esc(r.sid)}" class="warn">Delete</button></td></tr>`).join("")}</table>`
    : '<p class="muted small">None yet.</p>';
  for (const b of el.querySelectorAll("[data-del]")) b.onclick = async () => { if (confirm(`Delete the summary of ${b.dataset.del}? (raw data on the laptop is kept)`)) await remove(ref(rtdb, "runs/" + b.dataset.del)); };
}

// ==================================================================== SETTINGS
function fillTargets() { $("tCad").value = targets.cadence; $("tDrop").value = targets.drop; $("tWidth").value = targets.width; $("tSym").value = targets.sym; }
// Settings view.
function renderSettings() {
  fillTargets();
  const list = runList();
  const withCtx = list.filter((r) => r.context && (r.context.sleep_h != null || r.context.hrv_ms != null)).length;
  const withW = list.filter((r) => r.context?.weather).length;
  $("ctxStatus").textContent = `${list.length} runs: ${withCtx} with sleep/HRV, ${withW} with weather.`;
}
$("btnTargets").onclick = async () => {
  const t = { cadence: Number($("tCad").value) || TARGET_DEFAULTS.cadence, drop: Number($("tDrop").value) || TARGET_DEFAULTS.drop,
    width: Number($("tWidth").value) || TARGET_DEFAULTS.width, sym: Number($("tSym").value) || TARGET_DEFAULTS.sym };
  targets = t; LS.set("strideTargets", t);
  try { await set(ref(rtdb, "profile/targets"), t); $("targetsMsg").textContent = "Saved"; } catch (e) { $("targetsMsg").textContent = "Saved on this phone (" + permissionHint(e) + ")"; }
};
$("btnGoogle").onclick = async () => {
  const t = await auth.currentUser.getIdToken();
  location.href = "/api/google/start?idToken=" + encodeURIComponent(t);   // Cloud Function: OAuth, token kept server-side
};
$("btnExport").onclick = () => stDownload(`stride_runs_${new Date().toISOString().slice(0, 10)}.json`, JSON.stringify(runs, null, 1));

// ---------------------------------------------------------------- boot
renderCalSteps();
renderMarkCount();
fillTargets();
showLab("devices");
