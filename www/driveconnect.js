// SPDX-License-Identifier: MIT
// DRIVE Connect section: tells the DRIVE Connect app about the simulated drives, one connection file per drive
// (made by the device's module) in its connections folder, then the scan (drive/config/connections-to-drives).
//
// The page does it with the user's own ctrlX login (WebDAV and Data Layer REST), only when a button is pressed, and only
// touches files named ecat-sim-*.json. Nothing in the simulator depends on it.

"use strict";
// h, button() come from app.js; TOKEN, api(), banner(), $() from framework/ctrlx.js; UI from framework/ui.js.

const DC_FOLDER = "/solutions/webdav/appdata/DRIVEConnect/connections/";
const DC_NODES = "/automation/api/v2/nodes/";
const DC_OWN = /^ecat-sim-.*\.json$/;
const dcHost = h("div");
const dc = { drives: [], files: null, listed: null, failed: [], note: "", key: "", busy: false };

async function dcFetch(what, url, options = {}, accept = []) {
  let r;
  try {
    r = await fetch(url, { ...options, headers: { Authorization: "Bearer " + TOKEN, ...(options.headers || {}) } });
  } catch (e) { throw new Error(`${what}: no connection`); }
  if (r.ok || accept.includes(r.status)) return r;
  const why = r.status === 401 || r.status === 403 ? "your ctrlX user may not do this"
    : r.status === 404 ? "not found (is the DRIVE Connect app installed and enabled?)"
    : r.status === 408 || r.status === 504 ? "DRIVE Connect did not answer in time" : `${r.status} ${r.statusText}`;
  throw new Error(`${what}: ${why}`);
}
async function dcNode(what, path, options) {
  return (await (await dcFetch(what, DC_NODES + path, options)).json()).value;
}

/** Our own connection files in DRIVE Connect's folder. */
async function dcFiles() {
  const r = await dcFetch("DRIVE Connect's connections folder", DC_FOLDER, { method: "PROPFIND", headers: { Depth: "1" } });
  const xml = new DOMParser().parseFromString(await r.text(), "application/xml");
  return [...xml.getElementsByTagNameNS("DAV:", "href")]
    .map((e) => decodeURIComponent(e.textContent.split("/").pop())).filter((n) => DC_OWN.test(n));
}

/** The simulated drives whose module offers a connection file. */
async function dcDrives() {
  const out = [];
  for (const dev of (busData && busData.modules && busData.modules.devices) || []) {
    if (dev.status !== "running" || !(dev.net || []).length) continue;
    const state = await api("GET", `/devices/${dev.position}/state`);
    const file = (state.files || []).find((f) => DC_OWN.test(f.name));
    if (!file) continue;
    const p = JSON.parse(file.text)[0].properties;
    out.push({ device: dev.name, name: p.serial, ip: p.ip, file: file.name, text: file.text });
  }
  return out;
}

async function dcRead() {
  dc.note = "";
  dc.drives = await dcDrives();
  try {
    dc.files = await dcFiles();
    dc.listed = await dcNode("DRIVE Connect's drives", "devices/drives?type=browse") || [];
    try { dc.failed = await dcNode("", "drive/config/last-failed-connections-to-drives") || []; } catch (e) { dc.failed = []; }
  } catch (e) {
    dc.files = dc.listed = null;
    dc.note = e.message;
  }
}

function dcStatus(d) {
  if (!dc.listed) return ["unknown", "bad", dc.note];
  if (!dc.files.includes(d.file)) return dc.listed.includes(d.name)
    ? ["still listed", "", "Its connection file is gone; DRIVE Connect drops it at its next scan"]
    : ["not connected", "", "DRIVE Connect doesn't know this drive yet: press Connect"];
  if (dc.listed.includes(d.name)) return ["connected", "", "DRIVE Connect lists this drive"];
  return dc.failed.includes(d.ip) ? ["not answering", "bad", "DRIVE Connect tried this address without success"]
    : ["not listed", "bad", "DRIVE Connect has the connection file but doesn't list the drive: press Connect"];
}

function drawDc() {
  const stale = (dc.files || []).filter((f) => !dc.drives.some((d) => d.file === f));
  dcHost.replaceChildren(UI.table([
    { label: "Device", hint: "The simulated device on the bus", get: (d) => d.device },
    { label: "Drive name", hint: "The drive's name in DRIVE Connect: its type and serial number (setting \"Serial number\" in the device's Details)", get: (d) => d.name, cls: "ui-mono" },
    { label: "Address", hint: "The drive's own address, reachable only for apps on this ctrlX", get: (d) => d.ip, cls: "ui-mono" },
    { label: "In DRIVE Connect", hint: "Whether DRIVE Connect lists the drive", get: (d) => { const [t, cls, why] = dcStatus(d); return h("span", { class: cls, title: why }, t); } },
  ], dc.drives, { key: (d) => d.file, empty: "No simulated drive that DRIVE Connect could reach" }),
  ...(dc.note ? [h("p", { class: "hint" }, dc.note)] : []),
  ...(stale.length ? [h("p", { class: "hint" }, `Connection files of drives no longer on the bus: ${stale.join(", ")} (Connect or Remove deletes them)`)] : []));
}

/** The scan. Already connected drives can be missing from the list for a moment after it, so it waits for them. */
async function dcScan(done) {
  await dcFetch("DRIVE Connect's scan", DC_NODES + "drive/config/connections-to-drives", { method: "PUT" });
  for (let i = 0; i < 10; i++) {
    dc.listed = await dcNode("DRIVE Connect's drives", "devices/drives?type=browse") || [];
    if (done()) return;
    await new Promise((r) => setTimeout(r, 1000));
  }
}
async function dcDelete(names) {
  for (const n of names) await dcFetch(`Delete ${n}`, DC_FOLDER + encodeURIComponent(n), { method: "DELETE" }, [404]);
}
async function dcRun(work) {
  dc.busy = true;
  try { await work(); } finally {
    try { await dcRead(); } finally { dc.busy = false; drawDc(); }
  }
}

const dcConnect = () => dcRun(async () => {
  dc.drives = await dcDrives();
  if (!dc.drives.length) throw new Error("No simulated drive that DRIVE Connect could reach");
  await dcDelete((await dcFiles()).filter((f) => !dc.drives.some((d) => d.file === f)));
  for (const d of dc.drives) {
    await dcFetch(`Save ${d.file}`, DC_FOLDER + encodeURIComponent(d.file), { method: "PUT", body: d.text, headers: { "Content-Type": "application/json" } });
  }
  const missing = () => dc.drives.filter((d) => !dc.listed.includes(d.name));
  await dcScan(() => !missing().length);
  const m = missing();
  if (m.length) throw new Error(`DRIVE Connect doesn't list ${m.map((d) => `${d.device} (${d.ip})`).join(", ")}`);
  banner(`DRIVE Connect lists ${dc.drives.length === 1 ? "the simulated drive" : `all ${dc.drives.length} simulated drives`}`, true);
});

const dcRemove = () => dcRun(async () => {
  dc.drives = await dcDrives();
  const files = await dcFiles();
  await dcDelete(files);
  const left = () => dc.drives.filter((d) => dc.listed.includes(d.name));
  await dcScan(() => !left().length);
  banner(`${files.length} connection file${files.length === 1 ? "" : "s"} removed` + (left().length ? "; DRIVE Connect still lists the drives until its next scan" : " from DRIVE Connect"), true);
});

/** Called after every bus poll: reads DRIVE Connect's side again only when the devices changed. */
async function dcBusChanged() {
  const key = JSON.stringify(((busData.modules || {}).devices || []).map((d) => [d.name, d.status, d.net && d.net.map((n) => n.address), d.al === 1, d.settings]));
  if (key === dc.key || dc.busy) return;
  dc.key = key;
  dc.busy = true;
  try { await dcRead(); } catch (e) { dc.note = e.message; } finally { dc.busy = false; }
  drawDc();
}

$("driveconnect").replaceChildren(UI.section("DRIVE Connect", dcHost, { key: "driveconnect", buttons: [
  button("Connect", "Make the simulated drives known to the DRIVE Connect app: saves one connection file per drive in its configuration and starts its scan. Press it again after adding a drive", "play", dcConnect),
  button("Remove", "Take the simulated drives out of DRIVE Connect again: deletes ecat-sim's connection files and starts its scan. Do this before you go back to the real EtherCAT master", "delete", dcRemove),
] }));
