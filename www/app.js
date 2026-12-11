// SPDX-License-Identifier: MIT
// EtherCAT Simulator UI: what the simulated master serves, and the log of every access to it.

"use strict";
// TOKEN, api(), banner(), $() and every() come from framework/ctrlx.js; UI from framework/ui.js.
// Input variables are written on Enter (STANDARD.md §6: direct write; the process image is the app's own).

const h = UI.h;
const MASTER = "fieldbuses/ethercat/master/instances/ethercatmaster/";
const OPS = ["read", "write", "create", "remove", "metadata", "browse", "rt-output"];
const MAX_ROWS = 5000;

let entries = [];                // newest last
let lastN = 0;
let paused = false;
let query = "";
let shownOps = new Set(["read", "write", "create", "remove", "rt-output"]);   // metadata and browse are noisy

const short = (p) => (p || "").startsWith(MASTER) ? "…/" + p.slice(MASTER.length) : p;
const time = (t) => { const d = new Date(t * 1000); return d.toLocaleTimeString() + "." + String(d.getMilliseconds()).padStart(3, "0"); };
const text = (v) => v === undefined ? "" : typeof v === "string" ? v : JSON.stringify(v);

// ---------- status ----------

const statusHost = h("div");
$("status").replaceChildren(UI.section("Status", statusHost, { key: "status" }));

function drawStatus(s) {
  const r = s.recording, d = s.served;
  const areas = d ? Object.entries(d.areas).map(([k, v]) => `${k}: ${v}`).join("; ") || "none" : "–";
  statusHost.replaceChildren(UI.settings([
    ["Recording", `${r.file}: ${r.nodes} nodes, ${r.types} types`, "The real master's tree, recorded read-only"],
    ["Recorded devices", `${r.slaves} on the bus, ${r.soe} SoE parameters, ${r.coe} CoE entries`, "Answers to slave_online_info, SoE and CoE requests"],
    ["Nodes served", d ? `${d.nodes} nodes, ${d.types} types` + (d.rejected.length ? `, ${d.rejected.length} refused: ${d.rejected.slice(0, 5).join(", ")}` : "") : "not on a Data Layer (development mode)", "Registered at the master's own addresses"],
    ["Realtime plug", s.plug, s.plug === "not connected" ? "datalayer-shm is not connected: no realtime areas, but every Data Layer access is still logged" : "datalayer-shm, needed for the realtime areas"],
    ["Realtime areas", areas, "realtime_data/input and output, as MOTION and the PLC use them"],
    ["Unrecorded paths", d ? d.catch_all : "–", "Catch-all under fieldbuses/ethercat/master/** so accesses to unknown paths are logged too"],
    ["Realtime cycles", d ? String(d.cycles) + (d.rt_error ? ` (error: ${d.rt_error})` : "") : "–", "Copies between the process images and the areas"],
    ["Cycle time", UI.field(String(s.cycle_ms), async (t) => {
      const v = Number(t);
      if (!Number.isFinite(v) || v < 1 || v > 100) throw new Error("a number from 1 to 100 is expected");
      await api("PATCH", "/config", { cycle_ms: v });
      banner(`Cycle time ${v} ms saved`, true);
    }, { hint: "Milliseconds between two copies of the process images" }), "ms; the real master on .22 ran at 4 ms"],
    ["Accesses", String(s.accesses), "Since the app started"],
    ["Log file", s.log_file, "Everything of this run, also what the page no longer shows"],
  ]));
}

// ---------- access log ----------

const logBody = h("div");
const countBadge = h("span", { class: "ui-count", title: "Entries shown / kept on the page" });
const filterCard = UI.searchCard({ placeholder: "Filter: path, IDN, value…", hint: "Shows only entries containing this text", small: true });
UI.search(filterCard.querySelector("input"), { delay: 150, onQuery: (q) => { query = q.toLowerCase(); drawLog(); }, onClear: () => { query = ""; drawLog(); } });
const opBoxes = h("span", { class: "ops" }, OPS.map((op) => h("label", { title: `Show ${op} accesses` },
  h("input", { type: "checkbox", checked: shownOps.has(op), onchange: (ev) => { ev.target.checked ? shownOps.add(op) : shownOps.delete(op); drawLog(); } }), " " + op)));
const pauseBtn = h("button", { class: "ui-btn", title: "Stop updating the list (new accesses are still logged)", onclick: () => {
  paused = !paused; pauseBtn.textContent = paused ? "Resume" : "Pause"; if (!paused) drawLog();
} }, "Pause");
const downloadBtn = h("button", { class: "ui-btn", title: "Download the whole access log of this run (JSON lines)",
  onclick: () => { location.href = API + "/log/file?token=" + encodeURIComponent(TOKEN); } }, UI.icon("download"), " Download");
const reportBtn = h("button", { class: "ui-btn", title: "Download one file with everything for the test: status, every access, calls per node, what was written, process images and MOTION's axis profiles and axes as they are now (also saved on the device)",
  onclick: makeReport }, UI.icon("save"), " Report");
async function makeReport() {
  // fetch + file save, so the page shows that the report is being made (reading MOTION's side takes seconds)
  reportBtn.disabled = true;
  const label = reportBtn.lastChild.textContent;
  reportBtn.lastChild.textContent = " Making report...";
  try {
    const r = await fetch(API + "/report", { headers: { Authorization: "Bearer " + TOKEN } });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const blob = await r.blob();
    const a = h("a", { href: URL.createObjectURL(blob), download: "ecat-sim-report-" + new Date().toISOString().slice(0, 19).replace(/[:T]/g, "") + ".json" });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  } catch (e) {
    banner("Report failed: " + e.message);
  } finally {
    reportBtn.disabled = false;
    reportBtn.lastChild.textContent = label;
  }
}
const clearBtn = h("button", { class: "ui-btn", title: "Clear the list on the page (the log file keeps everything)", onclick: async () => {
  await api("DELETE", "/log"); entries = []; drawLog(); loadSummary();
} }, UI.icon("delete"), " Clear");
$("log").replaceChildren(UI.section("Access log", h("div", {}, h("div", { class: "toolbar" }, filterCard, opBoxes, pauseBtn, reportBtn, downloadBtn, clearBtn), logBody),
  { key: "log", buttons: [countBadge] }));

function drawLog() {
  if (paused) return;
  const rows = entries.filter((e) => shownOps.has(e.op) && (!query || JSON.stringify(e).toLowerCase().includes(query))).slice(-500).reverse();
  countBadge.textContent = `${rows.length} / ${entries.length}`;
  logBody.replaceChildren(UI.table([
    { label: "#", hint: "Number of the access", get: (e) => String(e.n), num: true },
    { label: "Time", hint: "When it came", get: (e) => time(e.t), cls: "ui-mono" },
    { label: "Operation", hint: "read, write, create, remove, metadata, browse, or rt-output (output process data changed)", get: (e) => e.op },
    { label: "Path", hint: "Data Layer address (…/ = the master instance)", get: (e) => short(e.path), cls: "ui-mono" },
    { label: "Arguments / value", hint: "What the caller sent", get: (e) => text(e.args), cls: "ui-mono wrap" },
    { label: "Result", hint: "What the simulated master answered", get: (e) => h("span", { class: e.result && e.result !== "OK" ? "bad" : "" }, e.result || ""), },
    { label: "Answer", hint: "The value or reason given back", get: (e) => text(e.answer || e.note), cls: "ui-mono wrap" },
  ], rows, { empty: "No accesses yet", key: (e) => e.n }));
}

async function pollLog() {
  try {
    const r = await api("GET", "/log?since=" + lastN);
    if (r.total < lastN) { entries = []; lastN = 0; }          // the app restarted
    if (r.entries.length) {
      entries.push(...r.entries);
      lastN = r.entries[r.entries.length - 1].n;
      if (entries.length > MAX_ROWS) entries = entries.slice(-MAX_ROWS);
      drawLog();
    }
  } catch (e) { /* shown by the status poll */ }
}

// ---------- calls per node ----------

const summaryBody = h("div");
const refreshSummary = h("button", { class: "ui-btn", title: "Count again", onclick: () => loadSummary() }, "Refresh");
$("summary").replaceChildren(UI.section("Calls per node", summaryBody, { key: "summary", open: false, buttons: [refreshSummary] }));

async function loadSummary() {
  const rows = await api("GET", "/summary");
  summaryBody.replaceChildren(UI.table([
    { label: "Operation", hint: "Kind of access", get: (r) => r.op },
    { label: "Path", hint: "Data Layer address", get: (r) => short(r.path), cls: "ui-mono" },
    { label: "Calls", hint: "How often", get: (r) => String(r.calls), num: true },
  ], rows, { empty: "No accesses yet", filter: "Shows only rows containing this text", page: 100 }));
}

// ---------- process images ----------

const imageHosts = { input: h("div"), output: h("div") };
$("images").replaceChildren(
  UI.section("Input process data", imageHosts.input, { key: "input", open: false }),
  UI.section("Output process data", imageHosts.output, { key: "output", open: false }));

async function loadImage(area) {
  const host = imageHosts[area];
  if (host.closest("details") && !host.closest("details").open) return;
  if (host.querySelector(".ui-edit") && [...host.querySelectorAll(".ui-edit")].some((f) => f.uiBusy && f.uiBusy())) return;
  let vars;
  try { vars = await api("GET", "/image/" + area); } catch (e) { host.replaceChildren(h("p", { class: "hint" }, e.message)); return; }
  host.replaceChildren(UI.table([
    { label: "Variable", hint: "Name in the memory map (device/variable)", get: (v) => v.name, cls: "ui-mono" },
    { label: "Offset", hint: "Bit offset in the area (byte.bit)", get: (v) => `${Math.floor(v.bitoffset / 8)}.${v.bitoffset % 8}`, num: true },
    { label: "Bits", hint: "Size in bits", get: (v) => String(v.bitsize), num: true },
    { label: "Type", hint: "Data type", get: (v) => v.type.split("/").pop() },
    { label: "Value", hint: area === "input" ? "What MOTION and the PLC read; Enter writes" : "What MOTION and the PLC wrote",
      get: (v) => area === "input" && !Array.isArray(v.value)
        ? UI.field(typeof v.value === "boolean" ? v.value : String(v.value), async (t) => {
          const value = typeof v.value === "boolean" ? (t === true || t === "true") : Number(t);
          if (typeof value === "number" && !Number.isInteger(value) && !/real/.test(v.type)) throw new Error("a whole number is expected");
          await api("PUT", "/image/input", { name: v.name, value });
        }, { hint: `Value of ${v.name}` })
        : text(v.value), cls: "ui-mono" },
  ], vars, { filter: "Shows only variables containing this text", key: (v) => v.name }));
}
document.querySelectorAll("details").forEach((d) => d.addEventListener("toggle", () => { loadImage("input"); loadImage("output"); }));

// ---------- polling ----------

async function poll() {
  try {
    const s = await api("GET", "/state");
    drawStatus(s);
    $("conn").textContent = s.connected ? "Data Layer connected" : "Data Layer offline";
    $("conn").className = "chip " + (s.connected ? "ok" : "bad");
  } catch (e) {
    $("conn").textContent = "App not reachable";
    $("conn").className = "chip bad";
  }
}

drawLog();
poll();
loadSummary().catch((e) => banner(e.message));
every(1000, pollLog);
every(3000, poll);
every(2000, () => { loadImage("input"); loadImage("output"); });
