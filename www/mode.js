// SPDX-License-Identifier: MIT
// Mode section and dialog: the simulator takes over EtherCAT (simulated), plays the last devices of the real line
// (hybrid), or is off. Changing it needs ctrlX in SERVICE and the EtherCAT Master app enabled or disabled; the dialog
// does all of it, step by step, with the user's own ctrlX login. The simulator itself only gets its new mode (PUT /mode).

"use strict";
// h, button(), modeData, loadBus() come from app.js; TOKEN, api(), banner(), $() from framework/ctrlx.js; UI from framework/ui.js.

const MASTER_APP = "snap_rexroth-ethercatmaster";
const SCHEDULER = "/automation/api/v2/nodes/scheduler/admin/state";
const TASK_RESET = "/automation/api/v2/nodes/scheduler/tasks/ecatsim/watchdog/cyclic/error-count/reset";
const AXIS_OFF = ["DISABLED", "ERRORSTOP", "OUTDATED"];     // nothing moves and nothing is to be moved
const MODES = {
  simulated: ["Simulated", "The simulator takes over EtherCAT: every device of the configuration is simulated, nothing is needed on the cable. The EtherCAT Master app is disabled."],
  hybrid: ["Hybrid", "The real EtherCAT master runs the line. The first devices are real; the last ones are simulated and answer on the second network port, where the line's cable ends."],
  off: ["Off", "The simulator does nothing: no EtherCAT, no scheduler cycle, network port closed."],
};
const modeHost = h("div");
const ctrlx = { master: undefined, state: "", note: "", read: 0 };      // master: true | false | null (not installed)
let frames = null;                                                      // frame counter at the last poll, for the rate
let modeBusy = false;
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

async function ctrlxCall(what, method, url, body, missing) {
  let r;
  try {
    r = await fetch(url, { method, headers: { Authorization: "Bearer " + TOKEN, ...(body ? { "Content-Type": "application/json" } : {}) }, body: body && JSON.stringify(body) });
  } catch (e) { throw new Error(`${what}: no connection`); }
  if (r.status === 404 && missing !== undefined) return missing;
  if (!r.ok) {
    let why = `${r.status} ${r.statusText}`;
    if (r.status === 401 || r.status === 403) why = "your ctrlX user may not do this";
    else try { const p = JSON.parse(await r.text()); why = [p.title, p.detail].filter(Boolean).join(": ") || why; } catch (e) { /* no details */ }
    throw new Error(`${what}: ${why}`);
  }
  const text = await r.text();
  try { return text ? JSON.parse(text) : null; } catch (e) { throw new Error(`${what}: unexpected answer`); }
}
const schedulerState = async () => (await ctrlxCall("State of ctrlX", "GET", SCHEDULER)).value.state;
async function masterEnabled() {
  const all = await ctrlxCall("The installed apps", "GET", "/package-manager/api/v1/packages");
  const m = all.find((p) => p.id === MASTER_APP);
  return m ? !!m.enabled : null;
}
async function readCtrlx() {
  ctrlx.read = Date.now();
  try {
    [ctrlx.state, ctrlx.master] = await Promise.all([schedulerState(), masterEnabled()]);
    ctrlx.note = "";
  } catch (e) { ctrlx.master = undefined; ctrlx.state = ""; ctrlx.note = e.message; }
}

// ---------- the section ----------

const bad = (text, title) => h("span", { class: "bad", title }, text);
function masterRow() {
  const on = ctrlx.master, mode = modeData.mode;
  const shown = on === undefined ? "unknown" : on === null ? "not installed" : on ? "enabled" : "disabled";
  const wrong = (mode === "simulated" && on === true && "must be disabled in this mode: both would answer for the same bus")
    || (mode === "hybrid" && (on === false || on === null) && "must run in this mode: it is the master of the line");
  if (modeData.master_stuck && !wrong) return ["EtherCAT Master app", bad("stuck in Init", "It sees every device of the line, but doesn't start the bus"), h("span", {}, "The line answers, but the master doesn't start it. This happens when the simulator was updated while the master ran. ",
    button("Restart master", "ctrlX to SERVICE, the EtherCAT Master app off and on, ctrlX back. Axes must be switched off", null, restartMaster))];
  return ["EtherCAT Master app", wrong ? bad(shown, wrong) : shown, wrong ? `It ${wrong}. Change mode puts it right` : ctrlx.note || (mode === "simulated" ? "The simulator does its work" : mode === "hybrid" ? "The master of the line" : "Yours to enable or disable")];
}
function lineRows() {
  const l = modeData.line;
  if (modeData.mode !== "hybrid" || modeData.error) return [];
  if (modeData.halted) return [["Network port", bad(`${modeData.port}, no answers`, "The simulator doesn't answer"), "The whole line is lost, also the real devices. The cable is not the reason"]];
  if (!l || !l.open) return [["Network port", bad(`${modeData.port} not open`, (l && l.error) || ""), (l && l.error) || "It opens when the scheduler starts the task"]];
  const now = Date.now();
  let rate = "";
  if (frames && l.frames >= frames.n && now > frames.t) rate = `${Math.round((l.frames - frames.n) * 1000 / (now - frames.t))} frames/s`;
  frames = { n: l.frames, t: now };
  const answering = l.frames > 0 && rate !== "0 frames/s";
  return [["Network port", answering ? `${l.port}, ${rate || "answering"}` : bad(`${l.port}, no frames`, "No EtherCAT frame arrives"),
    answering ? `Frames come back after ${l.avg_us} µs on average, longest ${l.max_us} µs` : "Is the line's cable in this port, and does the EtherCAT master run?"]];
}
function drawMode() {
  const [label, what] = MODES[modeData.mode];
  $("mode-chip").textContent = label;
  $("mode-chip").className = "chip " + (modeData.error ? "bad" : modeData.mode === "off" ? "" : "ok");
  const names = modeData.devices.filter((d) => d.simulated).map((d) => d.name), real = modeData.devices.length - names.length;
  modeHost.replaceChildren(UI.settings([
    ["Mode", h("b", {}, label), what],
    modeData.error ? ["Problem", bad("not working", modeData.error), modeData.error] : null,
    modeData.halted ? ["Realtime task", bad("stopped", modeData.halted), haltedNote()] : null,
    masterRow(),
    ...lineRows(),
    modeData.mode === "hybrid" ? ["Simulated devices", names.join(", "), `${names.length} simulated, ${real} real`] : null,
  ]));
}
/** The task stays stopped until its error is reset in SERVICE. */
const haltedNote = () => h("span", {}, `This is a fault of the simulator, not of EtherCAT or a cable: ${modeData.halted}. `,
  button("Reset task", "ctrlX to SERVICE, reset the task's watchdog error, ctrlX back. Axes must be switched off", null, resetTask));
async function resetTask() {
  if (modeBusy) return;
  const before = await schedulerState();
  if (!await UI.confirmWrite("Reset the simulator's task?", "ctrlX goes to SERVICE and back: MOTION, the PLC and all other realtime apps stop meanwhile. "
    + "Errors MOTION has stored must be confirmed in the diagnostics of ctrlX afterwards.")) return;
  modeBusy = true;
  try {
    await axesOff();
    await goTo("SERVICE");
    try { await ctrlxCall("Reset of the task's error", "PUT", TASK_RESET, { type: "empty" }); } finally { await goTo(before); }
    banner("The simulator's task is reset", true);
  } finally { modeBusy = false; await loadBus().catch(() => {}); }
}
async function restartMaster() {
  if (modeBusy) return;
  const before = await schedulerState();
  if (!await UI.confirmWrite("Restart the EtherCAT Master app?", "ctrlX goes to SERVICE, the app is disabled and enabled, ctrlX goes back: MOTION, the PLC and all other realtime apps stop meanwhile. "
    + "It takes about a minute.")) return;
  modeBusy = true;
  try {
    await axesOff();
    await goTo("SERVICE");
    try { try { await setMaster(false); } finally { await setMaster(true); } } finally { await goTo(before); }
    banner("The EtherCAT Master app was restarted", true);
  } finally { modeBusy = false; await readCtrlx(); await loadBus().catch(() => {}); }
}
/** After every bus poll (app.js). ctrlX's side is read every 15 s. */
function modeChanged() {
  if (Date.now() - ctrlx.read > 15000 && !modeBusy) readCtrlx().then(drawMode);
  drawMode();
}

// ---------- the dialog ----------

/** Why this choice of simulated devices isn't possible ("": it is); the app checks it again before anything changes. */
function choiceProblem(devices) {
  if (!devices.length) return "The EtherCAT master has no configuration yet: download one with I/O Engineering or I/O Configurator";
  const first = devices.find((d) => d.simulated);
  if (!first) return "Set at least one device to Simulated";
  const after = devices.slice(devices.indexOf(first)).find((d) => !d.simulated);
  return after ? `${after.name} is real and comes after ${first.name}, which is simulated. The simulated devices must be the last ones on the line` : "";
}

/** What has to be done for a change, in order: [text, async work]. ctrlX goes back to the state it was in. */
function modeSteps(want, before) {
  const steps = [];
  const body = { mode: want.mode, port: want.port, simulated: want.simulated };
  steps.push(["Check the choice and that every axis is switched off", async () => {
    await api("PUT", "/mode", { ...body, check: true });
    await axesOff();
  }]);
  if (before.state !== "SERVICE") steps.push(["ctrlX to SERVICE", () => goTo("SERVICE")]);
  const setMode = [`Simulator to ${MODES[want.mode][0]}`, async () => {
    const r = await api("PUT", "/mode", body);
    if (r.error) throw new Error(r.error);
  }];
  const master = want.master !== before.master && before.master !== null ? [`${want.master ? "Enable" : "Disable"} the EtherCAT Master app`, () => setMaster(want.master)] : null;
  // only one of the two may have the EtherCAT master's nodes: whoever leaves goes first
  steps.push(...(want.mode === "simulated" ? [master, setMode] : [setMode, master]).filter(Boolean));
  if (before.state !== "SERVICE") steps.push([`ctrlX back to ${before.state}`, () => goTo(before.state)]);
  return steps;
}
async function axesOff() {
  const list = await ctrlxCall("The axes", "GET", "/automation/api/v2/nodes/motion/axs?type=browse", undefined, null);
  const on = [];
  for (const a of (list && list.value) || []) {
    const s = (await ctrlxCall(`State of ${a}`, "GET", `/automation/api/v2/nodes/motion/axs/${encodeURIComponent(a)}/state/opstate/plcopen`)).value;
    if (!AXIS_OFF.includes(s)) on.push(`${a} (${s})`);
  }
  if (on.length) throw new Error(`switch off first: ${on.join(", ")}`);
}
async function goTo(state) {
  let last = "";
  for (let i = 0; i < 45; i++) {                  // refused for a moment after an app was enabled or disabled: asked again
    try {
      if (await schedulerState() === state) return;
      if (i % 5 === 0) await ctrlxCall(`ctrlX to ${state}`, "PUT", SCHEDULER, { type: "object", value: { state } });
      last = "";
    } catch (e) { last = e.message; if (last.includes("may not")) throw e; }
    await wait(1000);
  }
  throw new Error(last || `ctrlX doesn't reach ${state}; see its diagnostics`);
}
async function setMaster(on) {
  const action = on ? "enable" : "disable", what = `${on ? "Enable" : "Disable"} the EtherCAT Master app`;
  const url = "/package-manager/api/v1/tasks";
  const task = await ctrlxCall(what, "POST", url, { action, parameters: { id: MASTER_APP } });
  for (let i = 0; i < 180; i++) {
    await wait(1000);
    let t;
    try { t = (await ctrlxCall(what, "GET", url)).find((x) => x.id === task.id); } catch (e) { continue; }     // the proxy reloads
    if (t && !["pending", "running"].includes(t.state) && t.state !== "done") {
      throw new Error(`${what}: ${(t.result && (t.result.detail || t.result.title)) || t.state}`);
    }
    if ((!t || t.state === "done") && await masterEnabled().catch(() => undefined) === on) return;
  }
  throw new Error(`${what}: not finished after 3 minutes`);
}

async function openModeDialog() {
  await Promise.all([loadBus(), readCtrlx()]);
  drawMode();
  if (!ctrlx.state) throw new Error(`The mode can't be changed from here: ${ctrlx.note}`);
  const before = { state: ctrlx.state, master: ctrlx.master, mode: modeData.mode };
  const devices = modeData.devices.map((d) => ({ ...d }));
  const want = { mode: before.mode, port: modeData.port, master: before.master };
  if (!devices.some((d) => d.simulated)) {          // suggestion: the I/O devices at the end of the line, else the last device
    for (let i = devices.length - 1; i >= 0 && !devices[i].why_not && (!devices[i].drive || i === devices.length - 1); i--) devices[i].simulated = true;
  }
  let offMaster = true;
  const options = h("div"), problem = h("p", { class: "mode-problem" }), plan = h("div"), dlg = h("dialog", { class: "mode-dlg" });
  let steps = [], running = false;

  function update() {
    want.simulated = want.mode === "hybrid" ? devices.filter((d) => d.simulated).map((d) => d.name) : undefined;
    want.master = before.master === null ? null : want.mode === "simulated" ? false : want.mode === "hybrid" ? true : offMaster;
    const p = want.mode !== "hybrid" ? "" : before.master === null ? "The EtherCAT Master app is not installed: the hybrid mode needs it" : choiceProblem(devices);
    problem.textContent = p;
    steps = modeSteps(want, before);
    const same = want.mode === before.mode && want.master === before.master && (want.mode !== "hybrid"
      || (want.port === modeData.port && modeData.devices.every((d, i) => d.simulated === devices[i].simulated)));
    plan.replaceChildren(h("h4", { title: "Each step waits for the one before; nothing goes on after a failed one" }, "What happens"), same ? h("p", { class: "hint" }, "Nothing: this is how it is now.") : h("ol", {}, steps.map(([t]) => h("li", {}, t))),
      h("p", { class: "hint" }, before.state === "SERVICE" ? "ctrlX is in SERVICE and stays there." : "MOTION, the PLC and all other realtime apps stop while ctrlX is in SERVICE."
        + (want.mode === "off" && typeof dc === "object" && dc.files && dc.files.length ? " DRIVE Connect still knows simulated drives: press Remove under DRIVE Connect first." : "")));
    go.disabled = !!p || same;
    go.title = p || (same ? "This is how it is now" : "Do the steps above now");
  }
  function drawOptions() {
    const rows = [];
    if (want.mode === "hybrid") {
      rows.push(["Network port", h("select", { class: "ui-edit", title: "The port the line's cable comes back to. The master's own port is not offered", onchange: (ev) => { want.port = ev.target.value; } },
        modeData.ports.map((x) => h("option", { value: x, selected: x === want.port }, x))), "Second port of the X3: XF10. Don't use it for anything else meanwhile"]);
    } else if (want.mode === "off" && before.master !== null) {
      rows.push(["EtherCAT Master app", h("label", { title: "Whether the real EtherCAT master runs afterwards" },
        h("input", { type: "checkbox", checked: offMaster, style: "height:auto;margin:0 6px 0 0", onchange: (ev) => { offMaster = ev.target.checked; update(); } }), "enabled"), "Without it there is no EtherCAT at all"]);
    }
    options.replaceChildren(...(rows.length ? [UI.settings(rows)] : []), ...(want.mode === "hybrid" ? [
      h("h4", { title: "From the configuration (ENI) of the EtherCAT master" }, "Devices, in the order of the line"),
      UI.table([
        { label: "Position", hint: "Position on the line", get: (d) => String(d.position), num: true },
        { label: "Device", hint: "Device name in the ENI", get: (d) => d.name },
        { label: "Address", hint: "EtherCAT address", get: (d) => String(d.address) },
        { label: "Is", hint: "Real: on the cable. Simulated: played by the simulator on the second port", get: (d) => {
          const s = h("select", { class: "ui-edit", "data-device": d.name, disabled: !!d.why_not, title: d.why_not || "Real: on the cable. Simulated: played by the simulator",
            onchange: (ev) => { d.simulated = ev.target.value === "simulated"; update(); } }, h("option", { value: "real" }, "Real"), h("option", { value: "simulated" }, "Simulated"));
          s.value = d.simulated ? "simulated" : "real";
          return s;
        } },
        { label: "Note", hint: "Servo drives, and why a device can only be real", get: (d) => d.why_not || (d.drive ? "Servo drive" : ""), cls: "ui-wrap" },
      ], devices, { key: (d) => d.name, cls: "mode-devices", empty: "No configuration" })] : []));
  }
  async function change() {
    running = modeBusy = true;
    dlg.querySelectorAll("input, select, button").forEach((x) => { x.disabled = true; });
    const items = [...plan.querySelectorAll("li")];
    problem.textContent = "";
    options.hidden = true;                         // only the steps matter now
    let at = 0;
    try {
      for (; at < steps.length; at++) {
        items[at].className = "now";
        items[at].scrollIntoView({ block: "nearest" });
        await steps[at][1]();
        items[at].className = "done";
      }
      dlg.close();
      banner(`Mode: ${MODES[want.mode][0]}`, true);
    } catch (e) {
      items[at].className = "failed";
      const now = await schedulerState().catch(() => "");
      const left = at ? `Stopped at step ${at + 1} of ${steps.length}. ` : "Nothing was changed. ";
      problem.textContent = `${left}${e.message}.` + (at && now ? ` ctrlX is in ${now}.` : "");
      close.disabled = false;
      close.textContent = "Close";
      if (now === "SERVICE" && before.state !== "SERVICE") {
        back.hidden = back.disabled = false;
        back.textContent = `Back to ${before.state}`;
      }
    } finally {
      running = modeBusy = false;
      await readCtrlx();
      await loadBus().catch(() => {});
    }
  }
  const go = button("Change", "Do the steps above now", null, change);
  go.classList.add("primary");
  go.onclick = () => change();                     // change() itself decides which buttons work again
  const close = button("Cancel", "Change nothing more", null, async () => dlg.close());
  const back = button("Back", "Only switch ctrlX back: the steps that were not done stay undone", null, async () => {
    back.textContent = "Switching…";
    try { await goTo(before.state); dlg.close(); } catch (e) { problem.textContent = e.message; back.textContent = `Back to ${before.state}`; }
  });
  back.hidden = true;
  dlg.addEventListener("cancel", (ev) => { if (running) ev.preventDefault(); });
  dlg.addEventListener("close", () => dlg.remove());
  dlg.append(h("h2", {}, "Who answers for the EtherCAT devices?"),
    h("div", {}, Object.entries(MODES).map(([key, [label, what]]) => h("label", { class: "mode-choice", title: what },
      h("input", { type: "radio", name: "mode", value: key, checked: key === want.mode, onchange: () => { want.mode = key; drawOptions(); update(); } }), h("b", {}, label), h("span", {}, what))),
    options, plan), h("div", { class: "mode-foot" }, problem, back, close, go));
  drawOptions();
  update();
  document.body.append(dlg);
  dlg.showModal();
}

$("mode").replaceChildren(UI.section("Mode", modeHost, { key: "mode", buttons: [
  button("Change mode", "Simulate all devices, only the last ones of the real line, or none", "play", openModeDialog)] }));
