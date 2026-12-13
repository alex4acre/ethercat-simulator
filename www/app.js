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

function cycleNote(c) {
  if (!c) return "ms";
  const from = { setting: "set here", scheduler: "from the scheduler task ctrlXAutomation", eni: "from the ENI; the scheduler's cycle time could not be read" }[c.source] || "";
  const warn = (title, text) => h("span", { style: "color: var(--warn)", title }, text);
  const by = c.trigger === "scheduler" ? h("span", { title: "The ctrlX scheduler runs the devices in the task ecatsim, right after MOTION's task" }, "; run by the scheduler")
    : c.trigger === "stopped" ? warn("The task ecatsim doesn't run: the process data stands still. " + (c.trigger_error || "It only runs while the scheduler is in Setup or Operating"), "; the scheduler task doesn't run")
      : h("span", { title: "The scheduler doesn't run the devices: the process data runs unevenly against MOTION" + (c.trigger_error ? ". Reason: " + c.trigger_error : "") }, "; own timer");
  const wd = c.halted ? warn(c.halted, ". The watchdog stopped it: see Mode") : c.tripped ? warn("Their cycle took longer than the cycle time several times in a row, so the simulator stopped them. MOTION's task is not affected", '. The devices were stopped: enter "automatic" or a number to start them again')
    : c.watchdog.startsWith("not set") ? warn(c.watchdog, ". No watchdog on the scheduler task") : "";
  return c.warning ? h("span", { style: "color: var(--warn)", title: 'Set it to "automatic" to follow the scheduler' }, "Warning: " + c.warning) : h("span", {}, `Now ${c.ms} ms` + (from ? `, ${from}` : ""), by, wd);
}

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
    ["Realtime cycles", d ? String(d.cycles) + (d.avg_us ? `, ${d.avg_us} µs on average, longest ${d.max_us} µs` : "") + (d.rt_error ? ` (error: ${d.rt_error})` : "") : "–", "Bus cycles since the bus started, and how long one takes"],
    ["Cycle time", UI.field(s.cycle_ms === null ? "automatic" : String(s.cycle_ms), async (t) => {
      const auto = /^(auto|automatic|)$/i.test(t.trim()), v = auto ? null : Number(t);
      if (!auto && (!Number.isFinite(v) || v < 1 || v > 100)) throw new Error('"automatic" or a number from 1 to 100 is expected');
      await api("PATCH", "/config", { cycle_ms: v });
      banner(auto ? "Cycle time follows the scheduler" : `Cycle time ${v} ms saved`, true);
    }, { hint: 'Milliseconds between two updates of the process data. "automatic" takes the cycle time of the scheduler task MOTION runs in (ctrlXAutomation) ; a number sets the task ecatsim of the simulator to another one' }), cycleNote(s.cycle)],
    ["Accesses", String(s.accesses), "Since the app started"],
    ["Log file", s.log_file, "Everything of this run, also what the page no longer shows"],
  ]));
}

// ---------- bus, devices, modules ----------
// Changes that rebuild the bus (ENI, module, data file) restart the simulated master: asked first (UI.confirmWrite).

const RESTART = "The simulated bus restarts: MOTION and the PLC see the EtherCAT master go away for a moment.";
const busHost = h("div"), devicesHost = h("div", { class: "devices" }), modulesHost = h("div");
let busData = null, modeData = null;                // GET /bus and GET /mode
const simulatedMode = () => !modeData || modeData.mode === "simulated";
const deviceBoxes = new Map();                 // device name -> {box, line (the closed line's cells), body}
const OPEN_KEY = "ecat-sim.devices.open";      // the open boxes, kept for the next visit
const openDevices = new Set((() => { try { return JSON.parse(localStorage.getItem(OPEN_KEY)) || []; } catch (e) { return []; } })());

function pickFiles(accept, multiple) {
  return new Promise((resolve) => {
    const inp = h("input", { type: "file", accept, multiple: !!multiple, style: "display:none" });
    inp.onchange = () => { resolve([...inp.files]); inp.remove(); };
    document.body.appendChild(inp);
    inp.click();
  });
}
function saveText(name, content) {
  const a = h("a", { href: URL.createObjectURL(new Blob([content], { type: "application/json" })), download: name });
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}
const b64 = (file) => new Promise((resolve, reject) => {
  const r = new FileReader();
  r.onload = () => resolve(String(r.result).split(",", 2)[1] || "");
  r.onerror = () => reject(new Error(`${file.name}: not readable`));
  r.readAsDataURL(file);
});
function button(label, hint, iconName, onclick, opts = {}) {
  const b = h("button", { class: "ui-btn", title: hint, disabled: !!opts.disabled }, iconName ? UI.icon(iconName) : null, label);
  b.onclick = async () => {
    b.disabled = true;
    try { await onclick(); } catch (e) { banner(e.message); } finally { b.disabled = !!opts.disabled; }
  };
  return b;
}

async function uploadEni() {
  const files = await pickFiles(".xml,.ini", true);
  const eni = files.find((f) => f.name.toLowerCase().endsWith(".xml")), ini = files.find((f) => f.name.toLowerCase().endsWith(".ini"));
  if (!eni) { if (files.length) banner("Pick the ENI (.xml), and its .ini with it if there is one"); return; }
  if (!UI.confirmWrite(`Use ${eni.name}${ini ? " + " + ini.name : ""} as the bus`, RESTART + " The ENI is saved as the EtherCAT master's configuration in the active configuration (the files there before are kept in ecat-sim/bus-backup)."))  return;
  const r = await api("PUT", "/bus", { eni_b64: await b64(eni), ini_b64: ini ? await b64(ini) : "" });
  banner(`Bus from ${eni.name}: ${r.devices.length} devices`, true);
  await loadBus();
}
async function busSource(source) {
  const what = source === "builtin" ? "Simulate the built-in bus (X3 .22, XCS2); the configured ENI stays where it is"
    : "Simulate the bus of the active configuration (the EtherCAT master's ENI)";
  if (!UI.confirmWrite(what, RESTART)) return;
  await api("PUT", "/bus/source", { source });
  banner(source === "builtin" ? "Built-in bus" : "Bus of the active configuration", true);
  await loadBus();
}
async function uploadModule() {
  const [f] = await pickFiles(".ecsm");
  if (!f) return;
  if (!UI.confirmWrite(`Install the module ${f.name}`, RESTART)) return;
  const r = await api("PUT", "/modules", await f.arrayBuffer(), { raw: true });
  const m = await r.json();
  banner(`Module ${m.name} ${m.version} installed`, true);
  await loadBus();
}
async function removeModule(m) {
  if (!UI.confirmWrite(`Remove the uploaded module ${m.name} ${m.version}`, RESTART + (m.builtin ? "" : " A built-in module of the same name takes over, if there is one."))) return;
  await api("DELETE", "/modules/" + encodeURIComponent(m.name));
  banner(`Module ${m.name} removed`, true);
  await loadBus();
}
async function uploadData(dev, spec) {
  const [f] = await pickFiles((spec.types || []).join(","));
  if (!f) return;
  if (!UI.confirmWrite(`Use ${f.name} as ${spec.title || spec.key} of ${dev.name}`, RESTART)) return;
  await api("PUT", `/devices/${encodeURIComponent(dev.name)}/data/${encodeURIComponent(spec.key)}?file=${encodeURIComponent(f.name)}`, await f.arrayBuffer(), { raw: true });
  banner(`${dev.name}: ${f.name} in use`, true);
  await loadBus();
}

async function downloadData(dev, spec) {
  const r = await api("GET", `/devices/${encodeURIComponent(dev.name)}/data/${encodeURIComponent(spec.key)}`, undefined, { raw: true });
  saveText(`${dev.name}-${dev.data[spec.key]}`, await r.text());
}
async function removeData(dev, spec) {
  if (!UI.confirmWrite(`Remove ${spec.title || spec.key} of ${dev.name}`, RESTART)) return;
  await api("DELETE", `/devices/${encodeURIComponent(dev.name)}/data/${encodeURIComponent(spec.key)}`);
  banner(`${dev.name}: ${spec.title || spec.key} removed`, true);
  await loadBus();
}
// The state of one data file of a device: its name (a parameter file: what it was made from), missing, or none
function dataShown(dev, spec) {
  const error = dev.data_errors[spec.key], info = dev.data_info[spec.key] || {};
  if (error) return h("span", { class: "bad", title: error }, "not used");
  if (!dev.data[spec.key]) return spec.required ? h("span", { class: "bad" }, "missing") : "none";
  return info.objects ? `${info.objects} objects` + (info.source ? ` from ${info.source}` : "") : dev.data[spec.key];
}
function dataNote(dev, spec) {
  const info = dev.data_info[spec.key] || {};
  return [dev.data_errors[spec.key], info.note, spec.note, spec.per === "device" && !spec.note ? "One per device" : "",
    spec.required ? "Needed to start the module" : ""].filter(Boolean).map((t) => t.replace(/\.$/, "")).join(". ");
}

const moduleOf = (dev) => (busData.modules.modules || []).find((m) => dev.module.startsWith(m.name + " "));
const hex = (n) => n === undefined || n === null ? "" : "0x" + Number(n).toString(16).toUpperCase().padStart(8, "0");
const STATUS_HINT = {
  running: "The module simulates the device", real: "The real device on the cable: the simulator has nothing to do with it", failed: "The module stopped: see the reason; the device's inputs keep their last values",
  "no module": "No module simulates this device: the master answers for it, its process data stays as it is, mailbox calls are not supported",
  "not started": "The module was not started",
};

function moduleChoice(dev) {
  const names = (busData.modules.modules || []).map((m) => m.name);
  const cur = dev.module ? dev.module.split(" ")[0] : "(none)";
  return UI.field(cur, async (v) => {
    const module = v === "(none)" ? "" : v;
    if (!UI.confirmWrite(`${dev.name}: simulate with ${module || "no module"}`, RESTART)) throw new Error("not changed");
    await api("PATCH", "/devices/" + encodeURIComponent(dev.name), { module });
    await loadBus();
  }, { choices: [...names, "(none)"], hint: "Which module simulates this device (picked automatically from the device's identity until set here)" });
}

// EtherCAT states, of the master and of one device (like slave_state on the real master)
const ESM = [["init", 1, "Init", "no mailbox, no process data: the drives answer neither parameter reads nor DRIVE Connect; a new ENI can be downloaded"],
  ["preop", 2, "PreOp", "parameters work, no process data"],
  ["safeop", 4, "SafeOp", "parameters and inputs work, the drives ignore the outputs"],
  ["op", 8, "Op", "everything works"]];
const esmName = (al) => (ESM.find((e) => e[1] === al) || ["", 0, al === 3 ? "Bootstrap" : "unknown"])[2];
const LEAVE_OP = "MOTION and the PLC lose the drives: an axis that is switched on goes into an error.";

function stateButtons(current, set, max = 8) {
  return h("div", { class: "esm" }, ESM.map(([key, al, label, what]) => {
    const b = button(label, al > max ? `${label}: the master must be in ${label} first` : `${label}: ${what}`, null, () => set(key, label, al), { disabled: al > max });
    if (current === al) b.classList.add("on");
    b.setAttribute("aria-pressed", String(current === al));
    return b;
  }));
}
async function masterState(key, label, al) {
  const now = (ESM.find((e) => e[0] === busData.bus.state) || ["", 0])[1];
  if (al < 8 && now === 8 && !UI.confirmWrite(`EtherCAT master to ${label}`, LEAVE_OP)) return;
  await api("PUT", "/bus/state", { state: key });
  banner(`EtherCAT master in ${label}`, true);
  await loadBus();
}
async function deviceEsm(dev, key, label, al) {
  if (al < 8 && dev.al === 8 && !UI.confirmWrite(`${dev.name} to ${label}`, LEAVE_OP)) return;
  await api("PUT", `/devices/${encodeURIComponent(dev.name)}/ethercat-state`, { state: key });
  banner(`${dev.name} in ${label}`, true);
  await loadBus();
}

function drawBus() {
  const b = busData.bus, m = busData.modules;
  const configured = !b.source.startsWith("built-in");
  const own = simulatedMode(), master = (ESM.find((e) => e[0] === b.state) || ["", own ? 3 : 0])[1];
  const rows = [
    ["EtherCAT state", own ? stateButtons(master, masterState) : esmName(master), own ? `${esmName(master)}: ${(ESM.find((e) => e[1] === master) || [0, 0, 0, "firmware download state"])[3]}`
      : "Of the real EtherCAT master, which sets it"],
    ["Bus", b.source, !own ? "Download a new ENI to the EtherCAT master, with every device in it, real and simulated" : configured ? "Download a new ENI from I/O Engineering (as to the real master) or upload one here"
      : "The bus built into the app; 'Configured bus' simulates the ENI of the active configuration"],
    ["Cycle time", b.cycle_us ? `${b.cycle_us} µs` : "–", "From the ENI's ini (CycleTimeUs)"],
    ["Process image", b.input_bytes !== undefined ? `inputs ${b.input_bytes} bytes, outputs ${b.output_bytes} bytes` : "–", "realtime_data/input and output, laid out like the real master"],
    ["Module host", m ? m.host : "–", "WebAssembly runtime for the device modules; native = all devices in one call per cycle"],
  ];
  if (!UI.busy(busHost)) busHost.replaceChildren(UI.settings(rows));
  drawDevices(m ? m.devices : [], master);
  drawModules();
}

// One folding box per device, in bus order, closed at first. The boxes stay in the page between refreshes; only
// their content is drawn again, and only while it is open and nothing in it is being edited.
function drawDevices(devices, master) {
  for (const [name, d] of deviceBoxes) if (!devices.some((x) => x.name === name)) { d.box.remove(); deviceBoxes.delete(name); }
  devices.forEach((dev, i) => {
    let d = deviceBoxes.get(dev.name);
    if (!d) {
      const line = h("span", { class: "dev-line" }), body = h("div");
      const box = UI.section(line, body, { key: "dev." + dev.name, open: openDevices.has(dev.name) });
      box.addEventListener("toggle", () => {
        if (box.open) openDevices.add(dev.name); else openDevices.delete(dev.name);
        try { localStorage.setItem(OPEN_KEY, JSON.stringify([...openDevices])); } catch (e) { /* private window */ }
        if (box.open) drawDevice(dev.name);
      });
      d = { box, line, body };
      deviceBoxes.set(dev.name, d);
    }
    if (devicesHost.children[i] !== d.box) devicesHost.insertBefore(d.box, devicesHost.children[i] || null);
    const real = dev.status === "real";
    d.line.replaceChildren(
      h("span", { title: "Position on the bus" }, String(dev.position)),
      h("span", { class: "dev-name", title: "Device name in the ENI" }, dev.name),
      h("span", { title: real ? "" : "The module simulating the device" }, real ? "–" : dev.module || "–"),
      real ? h("span", { title: "The state of a real device is shown by the EtherCAT master" }, "–")
        : h("span", { class: dev.al < master ? "bad" : null, title: "EtherCAT state: " + (dev.al < master ? "below the master's state" : "follows the master") }, esmName(dev.al)),
      h("span", { class: dev.status === "failed" ? "bad" : null, title: dev.error || STATUS_HINT[dev.status] || "" },
        (simulatedMode() || real ? "" : "simulated, ") + dev.status + (dev.error ? ": " + dev.error : "")));
    if (d.box.open) drawDevice(dev.name);
  });
  if (!devices.length) devicesHost.replaceChildren(h("p", { class: "hint" }, "No devices in the ENI"));
  else devicesHost.querySelectorAll(":scope > p").forEach((x) => x.remove());
}

async function drawDevice(name) {
  const d = deviceBoxes.get(name), dev = busData && (busData.modules.devices || []).find((x) => x.name === name);
  if (!d || !dev || UI.busy(d.body)) return;
  if (dev.status === "real") {
    d.body.replaceChildren(UI.settings([
      ["Device", "real", "On the cable between the EtherCAT master and this simulator's port. Make it simulated under Mode"],
      ["EtherCAT address", String(dev.address), "From the ENI"],
      ["Vendor / product", `${hex(dev.identity.vendorId)} / ${hex(dev.identity.productCode)}`, "Identity in the ENI"],
      ["Mailbox", dev.protocols.join(", ") || "none", "Mailbox protocols in the ENI"]]));
    return;
  }
  const mod = dev.module ? moduleOf(dev) : null;
  const parts = [];
  const settings = (mod ? mod.settings : []).map((s) => {
    const v = dev.settings[s.key] ?? s.default;
    return [s.title || s.key, UI.field(v, async (text) => {
      let value = text;
      if (s.type === "bool") value = text === "true";
      else if (s.type === "float" || s.type === "int") { value = Number(text); if (!Number.isFinite(value)) throw new Error("a number is expected"); }
      await api("PATCH", "/devices/" + encodeURIComponent(dev.name), { settings: { [s.key]: value } });
      dev.settings[s.key] = value;
    }, { hint: s.note || s.title }), (s.unit ? s.unit + ". " : "") + (s.note || ""), null, "set." + s.key];
  });
  const data = (mod ? mod.data : []).filter((spec) => spec.kind !== "coe" || dev.protocols.includes("CoE")).map((spec) => [spec.title || spec.key,
    h("div", { class: "data-file" }, h("div", {}, dataShown(dev, spec)), h("div", { class: "btn-row" },
      button("Upload", `Upload ${spec.title || spec.key} (${(spec.types || []).join(", ")}) for ${dev.name}`, "upload", () => uploadData(dev, spec)),
      spec.kind === "coe" && dev.data[spec.key] ? [
        button("Download", `Save the parameter file of ${dev.name}: every object with its value, to edit and upload again`, "download", () => downloadData(dev, spec)),
        button("Remove", `Remove the object dictionary; ${dev.name} has no CoE then`, "delete", () => removeData(dev, spec))] : null)),
    dataNote(dev, spec), null, "data." + spec.key]);
  const masterAl = (ESM.find((e) => e[0] === busData.bus.state) || ["", 3])[1];
  parts.push(UI.settings([
    simulatedMode() ? ["EtherCAT state", stateButtons(dev.al, (key, label, al) => deviceEsm(dev, key, label, al), masterAl), "This device only, never above the master's state; the master's next state change takes it along again"]
      : ["EtherCAT state", esmName(dev.al), "The real EtherCAT master sets it"],
    ["Module", moduleChoice(dev), (dev.module ? dev.module + ", " : "") + (dev.error || STATUS_HINT[dev.status] || dev.status)],
    ["EtherCAT address", String(dev.address), "From the ENI"],
    ["Vendor / product", `${hex(dev.identity.vendorId)} / ${hex(dev.identity.productCode)}`, "Identity in the ENI"],
    ["Mailbox", dev.protocols.join(", ") || "none", "Mailbox protocols in the ENI"],
    ...settings, ...data,
  ]));
  if (dev.net && dev.net.length) {
    parts.push(h("h4", { title: "TCP ports ecat-sim opened for this device; its module answers on them" }, "Network"),
      UI.settings(dev.net.map((p) => [`${p.address}:${p.port}`,
        h("span", { class: p.status === "listening" ? null : "bad" }, p.status + (p.connections ? `, ${p.connections} connected` : "")),
        "The device's own address, reachable only for apps on this ctrlX"])));
  }
  let state = null;
  if (dev.status === "running") {
    try { state = await api("GET", `/devices/${dev.position}/state`); } catch (e) { state = { error: e.message }; }
  }
  if (state && Array.isArray(state.files)) {
    for (const f of state.files) {
      parts.push(h("h4", { title: f.note }, f.title), UI.settings([[f.name,
        button("Download", `Save ${f.name}`, "download", () => saveText(f.name, f.text)), f.note]]),
        h("pre", { class: "ui-wrap" }, f.text));
    }
    delete state.files;
  }
  if (state && typeof state === "object") {
    parts.push(h("h4", { title: "What the module reports about its device" }, "Module state"),
      UI.settings(Object.entries(state).map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : String(v), ""])));
  }
  if (dev.log && dev.log.length) parts.push(h("h4", { title: "The module's last log lines" }, "Module log"), h("pre", { class: "ui-wrap module-log" }, dev.log.join("\n")));
  if (!UI.busy(d.body)) d.body.replaceChildren(...parts);       // someone may have started typing meanwhile
}

function drawModules() {
  const mods = busData.modules ? busData.modules.modules : [];
  modulesHost.replaceChildren(UI.table([
    { label: "Module", hint: "Module name", get: (m) => m.name },
    { label: "Version", hint: "Module version", get: (m) => m.version },
    { label: "Simulates", hint: "What the module simulates", get: (m) => m.title, cls: "ui-wrap" },
    { label: "Fits", hint: "Devices the module is picked for automatically", get: (m) => m.matches.map((x) => Object.entries(x).map(([k, v]) => `${k} ${Array.isArray(v) ? v.join("+") : hex(v)}`).join(", ")).join("; "), cls: "ui-wrap" },
    { label: "Source", hint: "Built into the app, or uploaded (app data)", get: (m) => m.builtin ? "built-in" : "uploaded" },
    { label: "", hint: "Remove an uploaded module", get: (m) => m.builtin ? "" : button("Remove", `Remove the uploaded module ${m.name}`, "delete", () => removeModule(m)) },
  ], mods, { key: (m) => m.name, empty: "No modules (wasmtime missing?)" }));
}

async function loadBus() {
  [busData, modeData] = await Promise.all([api("GET", "/bus"), api("GET", "/mode")]);
  document.body.dataset.mode = modeData.mode;
  if (window.modeChanged) modeChanged();          // mode.js (loaded after this file)
  drawBus();
  if (window.dcBusChanged) dcBusChanged();        // driveconnect.js (loaded after this file)
}

$("bus").replaceChildren(UI.section("Bus", h("div", {}, busHost, h("h4", { title: "The devices of the ENI, in bus order; click one to open it" }, "Devices"), devicesHost), { key: "bus", buttons: [
  button("Upload ENI", "Simulate the bus of an ENI file (pick the .xml, and its .ini with it); kept in the active configuration", "upload", uploadEni),
  button("Configured bus", "Simulate the bus of the active configuration: the ENI the EtherCAT master would run (downloaded by I/O Engineering)", "folder", () => busSource("configuration")),
  button("Built-in bus", "Simulate the bus built into the app (X3 .22 with the XCS2); the configured ENI is not touched", "undo", () => busSource("builtin")),
] }));
$("modules").replaceChildren(UI.section("Device modules", modulesHost, { key: "modules", buttons: [
  button("Upload module", "Install a device module (.ecsm); it replaces an installed module of the same name", "upload", uploadModule),
] }));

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

// area -> [section title, what its values are, editable]
const IMAGES = {
  from_devices: ["Machine side: from the devices", "What the devices give the machine. Realtime data for the PLC (read): fieldbuses/simulation/machine/instances/ecatsim/realtime_data/input"],
  to_devices: ["Machine side: to the devices", "What the machine gives the devices. Realtime data for the PLC (write): fieldbuses/simulation/machine/instances/ecatsim/realtime_data/output. Enter writes here too, until the PLC next changes a value", true],
  input: ["Input process data", "What MOTION and the PLC read from the bus. Enter writes; an input with a terminal is set there, others may be overwritten by the device's module in the next cycle", true],
  output: ["Output process data", "What MOTION and the PLC wrote to the bus"],
};
const imageHosts = Object.fromEntries(Object.keys(IMAGES).map((k) => [k, h("div")]));
const loadImages = () => Object.keys(IMAGES).forEach(loadImage);
$("images").replaceChildren(...Object.entries(IMAGES).map(([k, [title]]) => UI.section(title, imageHosts[k], { key: k, open: false })));

async function loadImage(area) {
  const host = imageHosts[area];
  if (host.closest("details") && !host.closest("details").open) return;
  if (host.querySelector(".ui-edit") && [...host.querySelectorAll(".ui-edit")].some((f) => f.uiBusy && f.uiBusy())) return;
  let vars;
  try { vars = await api("GET", "/image/" + area); } catch (e) { host.replaceChildren(h("p", { class: "hint" }, e.message)); return; }
  const [, hint, editable] = IMAGES[area];
  const machine = area.endsWith("_devices");
  host.replaceChildren(h("p", { class: "hint" }, hint), UI.table([
    { label: "Variable", hint: "Name in the memory map (device/variable)", get: (v) => v.name, cls: "ui-mono" },
    { label: "Offset", hint: "Bit offset in the area (byte.bit)", get: (v) => `${Math.floor(v.bitoffset / 8)}.${v.bitoffset % 8}`, num: true },
    { label: "Bits", hint: "Size in bits", get: (v) => String(v.bitsize), num: true },
    { label: "Type", hint: "Data type", get: (v) => v.type.split("/").pop() },
    ...(machine ? [{ label: "Unit", hint: "Unit of the value (a drive's: from its parameter file)", get: (v) => v.unit || "" }] : []),
    { label: "Value", hint, get: (v) => editable && !Array.isArray(v.value)
        ? UI.field(typeof v.value === "boolean" ? v.value : String(v.value), async (t) => {
          const value = typeof v.value === "boolean" ? (t === true || t === "true") : Number(t);
          if (typeof value === "number" && !Number.isFinite(value)) throw new Error("a number is expected");
          if (typeof value === "number" && !Number.isInteger(value) && !/real/.test(v.type)) throw new Error("a whole number is expected");
          await api("PUT", "/image/" + area, { name: v.name, value });
        }, { hint: `Value of ${v.name}` })
        : text(v.value), cls: "ui-mono" },
  ], vars, { filter: "Shows only variables containing this text", key: (v) => v.name }));
}
document.querySelectorAll("details").forEach((d) => d.addEventListener("toggle", loadImages));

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
loadBus().catch((e) => banner(e.message));
every(3000, () => loadBus().catch(() => {}));
loadSummary().catch((e) => banner(e.message));
every(1000, pollLog);
every(3000, poll);
every(2000, loadImages);
