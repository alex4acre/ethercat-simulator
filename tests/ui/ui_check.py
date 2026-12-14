#!/usr/bin/env python3
# SPDX-License-Identifier: MIT

"""End-to-end UI check in headless Firefox (tests/framework/uidriver.py), against the simulated ctrlX.

    ECAT_SIM_FAKE=1 ECAT_SIM_DATA=<new empty folder>/ecat-sim python3 -m app.main   # a FRESH backend each run
    /snap/bin/firefox.geckodriver --port 4444
    python3 tests/ui/ui_check.py <screenshot folder>    # with the Firefox snap: a folder under ~/snap/firefox/common

Stop the backend and geckodriver by PID afterwards.
"""

import base64
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import app  # noqa: E402
from tests.framework.uidriver import Browser  # noqa: E402

PORT = int(os.environ.get(app.ENV + "_PORT", app.PORT))
URL = f"http://127.0.0.1:{PORT}/{app.NAME}/"

b = Browser(webdriver=os.environ.get("WEBDRIVER", "http://127.0.0.1:4444"), screenshots=sys.argv[1] if len(sys.argv) > 1 else None)
try:
    b.open(URL + "?token=dev")
    b.check(b.until("$('conn').classList.contains('ok')"), "connection chip is green")
    b.check(b.until("$('status').textContent.includes('Now 4 ms, from the scheduler task ctrlXAutomation')"), "the cycle time follows the scheduler")
    b.check(b.js("return $('status').textContent.includes('own timer')"), "the page says what starts the cycles")
    b.check(b.until("document.querySelector('#status .ui-settings') !== null"), "status is a settings table")
    b.check(b.until("[...document.querySelectorAll('#log tbody tr')].length >= 5"), "the demo accesses are in the log")
    b.check(b.js("return document.querySelector('#log tbody').textContent.includes('S-0-0076')"), "SoE answers are shown")
    b.check(b.js("return document.querySelector('#log tbody').textContent.includes('INVALID_ADDRESS')"), "the unrecorded path is shown")
    b.shot("log")
    b.js("const i = document.querySelector('#log .ui-filter input, #log input[type=search], #log .toolbar input:not([type=checkbox])'); i.value = 'S-0-0326'; i.dispatchEvent(new Event('input', {bubbles: true}))")
    b.check(b.until("[...document.querySelectorAll('#log tbody tr')].length === 1"), "the filter keeps the one matching entry")
    dev = "document.querySelector('.devices details.ui-sec')"
    b.check(b.until(dev + " !== null") and not b.js("return " + dev + ".open"), "a device is a folding box, closed at first")
    b.check(b.js("return " + dev + ".querySelector('summary').textContent.includes('ctrlX_DRIVE_XCS2_F_H_SoE_') && " + dev + ".querySelector('summary').textContent.includes('running')"), "its closed line shows name and status")
    b.js("document.querySelectorAll('details').forEach((d) => d.open = true); document.querySelector('#images details').dispatchEvent(new Event('toggle'))")
    b.check(b.until("document.querySelector('#images tbody tr') !== null && document.querySelector('#images').textContent.includes('Master/States.Current')"), "process images are listed")
    b.shot("images")
    # the bus, its devices and modules (0.2)
    b.check(b.js("return document.querySelector('#modules tbody').textContent.includes('soe-servo')"), "soe-servo is listed as a module")
    b.check(b.until("document.querySelector('#bus').textContent.includes('Command execution time') && document.querySelector('#bus').textContent.includes('par.par')"), "device box: settings and data file")
    b.check(b.until("document.querySelector('#bus').textContent.includes('Module state')"), "device box: the module's state")
    b.check(b.until("document.querySelector('#bus').textContent.includes('127.0.1.1:35021') && document.querySelector('#bus').textContent.includes('listening')"), "device box: its own address and S/IP port")
    b.check(b.until("[...document.querySelectorAll('#bus pre')].some((x) => { try { return !!JSON.parse(x.textContent) && x.textContent.includes('127.0.1.1'); } catch (e) { return false; } })"), "device box: the DRIVE Connect connection file")
    b.check(b.js("return [...document.querySelectorAll('#bus button')].some((x) => x.textContent === 'Download' && x.title)"), "the connection file has a Download button")
    b.js("[...document.querySelectorAll('#bus h4')].find((x) => x.textContent === 'Network').scrollIntoView()")
    b.shot("network")
    widths = b.js("return [...document.querySelectorAll('#bus .ui-sec-btns .ui-btn')].map((x) => x.getBoundingClientRect().width)")
    b.check(len(set(round(w) for w in widths)) == 1, f"bus buttons all one width {widths}")
    b.js("window.scrollTo(0, 0)")
    b.shot("bus")
    # EtherCAT states: the master's buttons and one device's
    on = "[...document.querySelectorAll('%s .esm .ui-btn.on')].map((x) => x.textContent).join()"
    click = "window.confirm = () => true; [...document.querySelectorAll('%s .esm .ui-btn')].find((x) => x.textContent === '%s').click()"
    b.check(b.js("return " + on % "#bus .ui-settings") == "Op,Op", "master and device show Op")
    widths = b.js("return [...document.querySelectorAll('#bus .esm .ui-btn')].map((x) => x.getBoundingClientRect().width)")
    b.check(len(widths) == 8 and len(set(round(w) for w in widths)) == 1, f"state buttons one width {widths}")
    b.js("window.confirm = (t) => { window.asked = t; return false; }; [...document.querySelectorAll('#bus .esm .ui-btn')].find((x) => x.textContent === 'Init').click()")
    b.check(b.until("(window.asked || '').includes('MOTION')"), "leaving Op asks first")
    b.js(click % ("#bus", "SafeOp"))
    b.check(b.until(on % "#bus .ui-settings" + " === 'SafeOp,SafeOp'"), "SafeOp: the device follows the master")
    b.check(b.js("return [...document.querySelectorAll('#bus .esm')][1].querySelectorAll('button')[3].disabled"), "a device can't go above the master")
    b.js("window.scrollTo(0, 0)")
    b.shot("states")
    b.js("[...[...document.querySelectorAll('#bus .esm')][1].querySelectorAll('button')].find((x) => x.textContent === 'PreOp').click()")
    b.check(b.until(on % "#bus .ui-settings" + " === 'SafeOp,PreOp'"), "one device alone to PreOp")
    b.js(click % ("#bus", "Init"))
    b.check(b.until(on % "#bus .ui-settings" + " === 'Init,Init' && document.querySelector('#bus').textContent.includes('off in Init')"), "Init: the S/IP port is off")
    b.js(click % ("#bus", "Op"))
    b.check(b.until(on % "#bus .ui-settings" + " === 'Op,Op' && document.querySelector('#bus').textContent.includes('listening')"), "back to Op")
    # DRIVE Connect section, against a stand-in for its folder (WebDAV), drive list and scan
    b.check(b.until("document.querySelector('#driveconnect').textContent.includes('unknown')"), "without DRIVE Connect: status unknown, with the reason")
    b.js("const e = document.createElement('script'); e.textContent = arguments[0]; document.head.appendChild(e)", """
const real = window.fetch, dav = '/solutions/webdav/appdata/DRIVEConnect/connections/', nodes = '/automation/api/v2/nodes/';
const m = window.mock = { files: { 'browse_eoe0.json': '[]', 'ecat-sim-1009-Gone.json': '[]' }, listed: [], calls: [], mute: false };
const json = (v) => new Response(JSON.stringify({ type: 'arstring', value: v }), { status: 200 });
window.fetch = async (url, o = {}) => {
  const path = String(url), method = o.method || 'GET';
  if (path.startsWith(dav)) {
    const n = decodeURIComponent(path.slice(dav.length));
    m.calls.push(method + ' ' + n);
    if (method === 'PROPFIND') return new Response('<D:multistatus xmlns:D="DAV:"><D:response><D:href>' + dav + '</D:href></D:response>' + Object.keys(m.files).map((f) => '<D:response><D:href>' + dav + encodeURIComponent(f) + '</D:href></D:response>').join('') + '</D:multistatus>', { status: 207 });
    if (method === 'PUT') { m.files[n] = o.body; return new Response('', { status: 201 }); }
    if (method === 'DELETE') { delete m.files[n]; return new Response(null, { status: 204 }); }
  }
  if (path.startsWith(nodes)) {
    const n = path.slice(nodes.length);
    if (n === 'drive/config/connections-to-drives' && method === 'PUT') {
      m.calls.push('scan ' + (o.body === undefined));
      const now = m.mute ? [] : Object.values(m.files).flatMap((t) => JSON.parse(t)).map((c) => c.properties.serial);
      setTimeout(() => { m.listed = now; }, 1500);
      return json([]);
    }
    if (n.startsWith('devices/drives')) return json(m.listed);
    if (n.startsWith('drive/config/last-failed')) return json(m.mute ? ['127.0.1.1'] : []);
  }
  return real(url, o);
};
dc.key = ''; dcBusChanged();""")
    press = "[...document.querySelectorAll('#driveconnect button')].find((x) => x.textContent === '%s').click()"
    table = "document.querySelector('#driveconnect tbody').textContent"
    b.check(b.until(table + ".includes('not connected') && document.querySelector('#driveconnect').textContent.includes('ecat-sim-1009-Gone.json')"), "a drive DRIVE Connect doesn't know, and a leftover file")
    b.js(press % "Connect")
    b.check(b.until("document.querySelector('#driveconnect tbody td:last-child').textContent === 'connected'", timeout=15), "Connect: the drive is listed")
    b.check(b.js("return Object.keys(mock.files).sort().join()") == "browse_eoe0.json,ecat-sim-1001-ctrlX_DRIVE_XCS2_F_H_SoE.json", "own file written, leftover deleted, DRIVE Connect's own file kept")
    b.check(b.js("return mock.calls.includes('scan true')"), "the scan is written without a body")
    b.js("document.querySelector('#driveconnect').scrollIntoView()")
    b.shot("driveconnect")
    b.js(press % "Remove")
    b.check(b.until("document.querySelector('#driveconnect tbody td:last-child').textContent === 'not connected'", timeout=15), "Remove: the drive is gone")
    b.check(b.js("return Object.keys(mock.files).join()") == "browse_eoe0.json", "only DRIVE Connect's own file is left")
    b.js("mock.mute = true; " + press % "Connect")
    b.check(b.until("document.querySelector('#driveconnect tbody td:last-child').textContent === 'not answering' && document.querySelector('#banner').textContent.includes('127.0.1.1')", timeout=20), "a drive that doesn't answer is reported")
    widths = b.js("return [...document.querySelectorAll('#driveconnect .ui-sec-btns .ui-btn')].map((x) => x.getBoundingClientRect().width)")
    b.check(len(set(round(w) for w in widths)) == 1, f"DRIVE Connect buttons one width {widths}")
    b.check(not b.js("return [...document.querySelectorAll('button, input, a.ui-btn')].filter((e) => e.offsetParent && !e.title && !(e.closest('[title]'))).map((e) => e.outerHTML.slice(0, 80))"), "every control has a hover hint")
    # the machine side with I/O on the bus (0.5.0); last, because the bus is another one afterwards
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "recordings", "x3-22-1209")
    eni = base64.b64encode(open(os.path.join(folder, "master-22.xml"), "rb").read()).decode()
    req = urllib.request.Request(URL + "api/v1/bus", json.dumps({"eni_b64": eni}).encode(), {"Authorization": "Bearer dev", "Content-Type": "application/json"}, method="PUT")
    b.check(len(json.load(urllib.request.urlopen(req))["devices"]) == 8, "a bus with I/O uploaded")
    b.check(b.until("document.querySelector('#bus').textContent.includes('XI112108')", timeout=10), "the bus lists the I/O modules")
    sec = "[...document.querySelectorAll('#images details')].find((d) => d.textContent.includes('%s'))"
    to = sec % "Machine side: to the devices"
    row = "[...(" + to + ").querySelectorAll('tbody tr')].find((r) => r.textContent.includes('XI112108/In_Channel_3.Value'))"
    b.check(b.until(row + " !== undefined", timeout=10), "to the devices: the digital inputs are listed")
    b.check(b.until("(" + sec % "Machine side: from the devices" + ").textContent.includes('ctrlX_DRIVE_XCS2_F_H_SoE_/Position') && (" + sec % "Machine side: from the devices" + ").textContent.includes('mm')"), "from the devices: the drive's position in mm")
    b.js("const f = " + row + ".querySelector('select, input'); if (f.type === 'checkbox') f.click(); else { f.value = 'true'; f.dispatchEvent(new Event('change', {bubbles: true})); }")
    time.sleep(1)
    req = urllib.request.Request(URL + "api/v1/image/to_devices", headers={"Authorization": "Bearer dev"})
    b.check(next(v["value"] for v in json.load(urllib.request.urlopen(req)) if v["name"] == "XI112108/In_Channel_3.Value") is True, "an input switched on the page")
    # opening and closing the boxes, over a refresh and a reload
    lines = "[...document.querySelectorAll('.devices details.ui-sec')]"
    b.check(b.js("return " + lines + ".length") == 8 and b.js("return " + lines + ".map((d) => d.querySelector('.dev-line > span').textContent).join()") == "0,1,2,3,4,5,6,7", "eight boxes in bus order")
    lefts = b.js("return " + lines + ".map((d) => [...d.querySelectorAll('.dev-line > span')].map((c) => Math.round(c.getBoundingClientRect().left)).join())")
    b.check(len(set(lefts)) == 1, f"the closed lines' columns are aligned {set(lefts)}")
    b.js(lines + ".forEach((d) => { if (d.open) d.querySelector('summary').click(); }); window.scrollTo(0, 0)")
    b.check(b.until(lines + ".every((d) => !d.open)"), "all closed")
    b.shot("devices")
    b.js(lines + "[7].querySelector('summary').click()")
    b.check(b.until(lines + "[7].textContent.includes('Periphery supply present')"), "a click opens the I/O module's settings")
    b.js("window.box7 = " + lines + "[7]")
    time.sleep(4)
    b.check(b.js("return " + lines + "[7] === window.box7 && window.box7.open && !" + lines + "[0].open"), "it stays open over a refresh")
    b.js(lines + "[7].scrollIntoView()")
    b.shot("device-open")
    b.open(URL + "?token=dev")
    b.check(b.until(lines + ".length === 8 && " + lines + "[7].open && " + lines + "[7].textContent.includes('Module state')", timeout=10) and not b.js("return " + lines + "[0].open"), "and over a reload; the others stay closed")
    b.until("(" + to + ") !== undefined")
    b.js("(" + to + ").open = true")
    b.until(row + " !== undefined", timeout=10)
    b.js("(" + to + ").scrollIntoView()")
    b.shot("machine")
    # CoE: the ESI of a device, its parameter file (0.7.0)
    xi = lines + ".find((d) => d.textContent.includes('XI522001'))"
    b.js("const d = " + xi + "; if (!d.open) d.querySelector('summary').click()")
    b.check(b.until(xi + ".textContent.includes('Object dictionary (CoE)') && " + xi + ".textContent.includes('none')", timeout=10), "an I/O device can have an object dictionary; none at first")
    b.check(not b.js("return " + lines + "[0].textContent.includes('Object dictionary')"), "a drive without CoE has no such setting")
    from tests.test_coe import esi
    buttons = "[..." + xi + ".querySelectorAll('button')]"
    inject = "const e = document.createElement('script'); e.textContent = arguments[0]; document.head.appendChild(e)"
    b.js(inject, "window.confirm = () => true; HTMLInputElement.prototype.click = function () { const t = new DataTransfer(); t.items.add(new File(["
         + json.dumps(esi().decode()) + "], 'XI522001.xml')); this.files = t.files; this.dispatchEvent(new Event('change')); };")
    b.js(buttons + ".find((x) => x.textContent === 'Upload').click()")
    b.check(b.until(xi + " && " + xi + ".textContent.includes('9 objects from XI522001.xml')", timeout=15), "ESI uploaded: 9 objects")
    b.check(b.until(xi + ".textContent.replace(/\\s/g, '').includes('coe_objects9')", timeout=10), "the module has them")
    b.js(xi + ".scrollIntoView()")
    b.shot("coe")
    b.js(inject, "window.saved = null; URL.createObjectURL = (x) => { x.text().then((t) => { window.saved = t; }); return 'blob:x'; }; HTMLAnchorElement.prototype.click = () => {}")
    b.js(buttons + ".find((x) => x.textContent === 'Download').click()")
    b.check(b.until("window.saved && JSON.parse(window.saved).format === 'ecat-sim-coe/1'", timeout=10), "the parameter file downloaded")
    b.check(not b.js("return [...document.querySelectorAll('button, input, select')].filter((e) => e.offsetParent && !e.title && !(e.closest('[title]'))).map((e) => e.outerHTML.slice(0, 80))"), "every control has a hover hint (I/O bus)")
    b.js(buttons + ".find((x) => x.textContent === 'Remove').click()")
    b.check(b.until(xi + " && !" + xi + ".textContent.includes('9 objects')", timeout=15), "and removed again")
    # the mode (0.9.0), against a stand-in for ctrlX's scheduler, axes and installed apps
    eni = base64.b64encode(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "x3-8dev.xml"), "rb").read()).decode()
    req = urllib.request.Request(URL + "api/v1/bus", json.dumps({"eni_b64": eni}).encode(), {"Authorization": "Bearer dev", "Content-Type": "application/json"}, method="PUT")
    json.load(urllib.request.urlopen(req))
    b.open(URL + "?token=dev")
    b.js(inject, """
(() => {
  const real = window.fetch, c = window.cx = { state: 'OPERATING', master: false, axis: 'STANDSTILL', calls: [], fail: false };
  const json = (v, status = 200) => new Response(JSON.stringify(v), { status });
  window.fetch = async (url, o = {}) => {
    const path = String(url), method = o.method || 'GET';
    if (path.endsWith('/scheduler/admin/state')) {
      if (method === 'PUT') { const s = JSON.parse(o.body).value.state; c.calls.push(s); setTimeout(() => { c.state = s; }, 500); }
      return json({ type: 'object', value: { state: c.state } });
    }
    if (path.includes('/nodes/motion/axs?')) return json({ type: 'arstring', value: ['Axis_1'] });
    if (path.includes('/nodes/motion/axs/')) return json({ type: 'string', value: c.axis });
    if (path.endsWith('/packages')) return json([{ id: 'snap_rexroth-ethercatmaster', enabled: c.master }]);
    if (path.endsWith('/tasks')) {
      if (method === 'POST') {
        const t = JSON.parse(o.body); c.calls.push(t.action);
        c.task = { id: 't1', action: t.action, state: 'running' };
        setTimeout(() => { c.task.state = c.fail ? 'failed' : 'done'; c.task.result = { detail: 'made up' }; if (!c.fail) c.master = t.action === 'enable'; }, 800);
        return json(c.task, 201);
      }
      return json(c.task ? [c.task] : []);
    }
    if (path.endsWith('/error-count/reset')) { c.calls.push('reset ' + JSON.parse(o.body).type); c.halted = ''; return json(null); }
    if (c.stuck && method === 'GET' && path.endsWith('api/v1/mode')) { const d = await (await real(url, o)).json(); return json({ ...d, master_stuck: c.master ? c.stuck : false }); }
    if (c.halted && method === 'GET' && path.endsWith('api/v1/mode')) { const d = await (await real(url, o)).json(); return json({ ...d, halted: c.halted }); }
    if (path.endsWith('/mode') && method === 'PUT' && !JSON.parse(o.body).check) c.calls.push('mode ' + JSON.parse(o.body).mode);
    return real(url, o);
  };
  ctrlx.read = 0;
})()""")
    b.check(b.until("$('mode').textContent.includes('Simulated') && $('mode').textContent.includes('disabled')", timeout=10), "the mode box: simulated, the master app is disabled")
    dlg = "document.querySelector('dialog.mode-dlg')"
    opening = "[...document.querySelectorAll('#mode button')].find((x) => x.textContent === 'Change mode').click()"
    pick = dlg + ".querySelector('input[value=%s]').click()"
    pressd = "[...document.querySelectorAll('.mode-foot button')].find((x) => x.textContent.startsWith('%s'))"
    b.js(opening)
    b.check(b.until(dlg + " && " + dlg + ".open"), "Change mode opens the dialog")
    b.check(b.js("return " + pressd % "Change" + ".disabled"), "nothing to change yet")
    b.js(pick % "hybrid")
    b.check(b.js("return [...document.querySelectorAll('.mode-devices select')].map((x) => x.value + (x.disabled ? '*' : '')).join()") == "real,real,real," + ",".join(["simulated"] * 5), "suggested: drives real, the I/O at the end simulated")
    b.check(b.js("return document.querySelector('.mode-devices').textContent.includes('Servo drive')"), "servo drives are marked")
    steps = "[...document.querySelectorAll('.mode-dlg ol li')].map((x) => x.textContent).join('|')"
    b.check(b.js("return " + steps) == "Check the choice and that every axis is switched off|ctrlX to SERVICE|Simulator to Hybrid|Enable the EtherCAT Master app|ctrlX back to OPERATING", "the steps to Hybrid are listed")
    b.check(not b.js("return [...document.querySelectorAll('dialog button, dialog input, dialog select')].filter((e) => e.offsetParent && !e.title && !(e.closest('[title]'))).length"), "every control in the dialog has a hover hint")
    b.shot("mode-dialog")
    last = "const x = [...document.querySelectorAll('.mode-devices select')][7]; x.value = '%s'; x.dispatchEvent(new Event('change'))"
    b.js(last % "real")
    b.check(b.js("return document.querySelector('.mode-problem').textContent.includes('must be the last ones') && " + pressd % "Change" + ".disabled"), "a real device after a simulated one is refused")
    b.js(last % "simulated")
    b.js(pressd % "Change" + ".click()")
    b.check(b.until("document.querySelector('.mode-problem').textContent.includes('Nothing was changed. switch off first: Axis_1 (STANDSTILL)')", timeout=10) and b.js("return cx.calls.length") == 0, "an axis that is on stops it before anything changes")
    b.js("cx.axis = 'DISABLED'; cx.fail = true; " + pressd % "Close" + ".click(); ")
    b.until(dlg + " === null")
    b.js(opening)
    b.until(dlg + " !== null")
    b.js(pick % "hybrid")
    b.js(pressd % "Change" + ".click()")
    b.check(b.until("document.querySelector('.mode-problem').textContent.includes('Stopped at step 4 of 5') && document.querySelector('.mode-problem').textContent.includes('ctrlX is in SERVICE')", timeout=20), "a failure says where it stopped and the state of ctrlX")
    b.shot("mode-failed")
    b.js("cx.fail = false; " + pressd % "Back to" + ".click()")
    b.check(b.until(dlg + " === null && cx.state === 'OPERATING'", timeout=10), "Back to OPERATING")
    b.check(b.until("$('mode-chip').textContent === 'Hybrid' && $('mode').textContent.includes('must run in this mode')", timeout=10), "the box says that the master app has to run")
    b.js("cx.calls = []; " + opening)
    b.until(dlg + " !== null")
    b.js(pressd % "Change" + ".click()")
    b.check(b.until(dlg + " === null && cx.master", timeout=20) and b.js("return cx.calls.join()") == "SERVICE,mode hybrid,enable,OPERATING", "the second try finishes")
    b.check(b.until(lines + ".filter((d) => d.textContent.includes('simulated, ')).length === 5 && " + lines + ".filter((d) => d.querySelector('.dev-line').textContent.endsWith('real')).length === 3", timeout=10), "each device says real or simulated")
    b.check(b.js("return !document.querySelector('#bus .esm') && !document.querySelector('#bus .ui-sec-btns').offsetParent"), "no state buttons and no ENI upload in Hybrid")
    b.check(b.js("return !!document.querySelector('#driveconnect table').offsetParent"), "DRIVE Connect is there in Hybrid")
    b.js("window.scrollTo(0, 0)")
    b.shot("mode-hybrid")
    b.js("window.confirm = () => true; cx.calls = []; cx.halted = \"the scheduler's watchdog stopped the task ecatsim after 101 missed cycles; the cycle was sending frame 1 (cycle 4711)\"")
    b.check(b.until("$('mode').textContent.includes('This is a fault of the simulator') && $('mode').textContent.includes('not of EtherCAT or a cable') && $('mode').textContent.includes('sending frame 1')", timeout=10), "a stopped task is said, with the place")
    b.shot("mode-halted")
    b.js("[...document.querySelectorAll('#mode button')].find((x) => x.textContent === 'Reset task').click()")
    b.check(b.until("cx.calls.join() === 'SERVICE,reset empty,OPERATING' && !$('mode').textContent.includes('This is a fault of the simulator')", timeout=20), "Reset task: SERVICE, reset, back")
    b.js("cx.calls = []; cx.stuck = true")
    b.check(b.until("$('mode').textContent.includes('stuck in Init')", timeout=10), "a master that doesn't start the bus is said")
    b.shot("mode-stuck")
    b.js("[...document.querySelectorAll('#mode button')].find((x) => x.textContent === 'Restart master').click(); setTimeout(() => { cx.stuck = false; }, 2500)")
    b.check(b.until("cx.calls.join() === 'SERVICE,disable,enable,OPERATING' && !$('mode').textContent.includes('stuck in Init') && document.body.textContent.includes('The EtherCAT Master app was restarted')", timeout=30), "Restart master: SERVICE, off, on, back")
    for mode, calls in (("off", "SERVICE,mode off,OPERATING"), ("simulated", "SERVICE,disable,mode simulated,OPERATING")):
        b.js("cx.calls = []; " + opening)
        b.until(dlg + " !== null")
        b.js(pick % mode)
        b.shot("mode-to-" + mode)
        b.js(pressd % "Change" + ".click()")
        b.check(b.until(dlg + " === null && document.body.dataset.mode === '" + mode + "'", timeout=20) and b.js("return cx.calls.join()") == calls, f"to {mode}: {calls}")
        b.js("window.scrollTo(0, 0)")
        b.shot("mode-" + mode)
    b.check(b.js("return !!document.querySelector('#bus .esm')"), "simulated again: the state buttons are back")
finally:
    b.close()
    code = b.finish()
sys.exit(code)
