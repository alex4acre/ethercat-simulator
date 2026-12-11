#!/usr/bin/env python3
# SPDX-License-Identifier: MIT

"""End-to-end UI check in headless Firefox (tests/framework/uidriver.py), against the simulated ctrlX.

    ECAT_SIM_FAKE=1 ECAT_SIM_DATA=<a folder that doesn't exist yet> python3 -m app.main   # a FRESH backend each run
    /snap/bin/firefox.geckodriver --port 4444
    python3 tests/ui/ui_check.py <screenshot folder>    # with the Firefox snap: a folder under ~/snap/firefox/common

Stop the backend and geckodriver by PID afterwards.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import app  # noqa: E402
from tests.framework.uidriver import Browser  # noqa: E402

PORT = int(os.environ.get(app.ENV + "_PORT", app.PORT))
URL = f"http://127.0.0.1:{PORT}/{app.NAME}/"

b = Browser(webdriver=os.environ.get("WEBDRIVER", "http://127.0.0.1:4444"), screenshots=sys.argv[1] if len(sys.argv) > 1 else None)
try:
    b.open(URL + "?token=dev")
    b.check(b.until("$('conn').classList.contains('ok')"), "connection chip is green")
    b.check(b.until("document.querySelector('#status .ui-settings') !== null"), "status is a settings table")
    b.check(b.until("[...document.querySelectorAll('#log tbody tr')].length >= 5"), "the demo accesses are in the log")
    b.check(b.js("return document.querySelector('#log tbody').textContent.includes('S-0-0076')"), "SoE answers are shown")
    b.check(b.js("return document.querySelector('#log tbody').textContent.includes('INVALID_ADDRESS')"), "the unrecorded path is shown")
    b.shot("log")
    b.js("const i = document.querySelector('#log .ui-filter input, #log input[type=search], #log .toolbar input:not([type=checkbox])'); i.value = 'S-0-0326'; i.dispatchEvent(new Event('input', {bubbles: true}))")
    b.check(b.until("[...document.querySelectorAll('#log tbody tr')].length === 1"), "the filter keeps the one matching entry")
    b.js("document.querySelectorAll('details').forEach((d) => d.open = true); document.querySelector('#images details').dispatchEvent(new Event('toggle'))")
    b.check(b.until("document.querySelector('#images tbody tr') !== null && document.querySelector('#images').textContent.includes('Master/States.Current')"), "process images are listed")
    b.shot("images")
    # the bus, its devices and modules (0.2)
    b.check(b.until("document.querySelectorAll('#bus tbody').length > 1 && document.querySelectorAll('#bus tbody')[1].textContent.includes('ctrlX_DRIVE_XCS2_F_H_SoE_')"), "the bus lists the XCS2")
    b.check(b.js("return document.querySelectorAll('#bus tbody')[1].textContent.includes('running')"), "its module runs")
    b.check(b.js("return document.querySelector('#modules tbody').textContent.includes('soe-servo')"), "soe-servo is listed as a module")
    b.js("[...document.querySelectorAll('#bus tbody button')].find((x) => x.textContent === 'Details').click()")
    b.check(b.until("document.querySelector('#bus').textContent.includes('Command execution time') && document.querySelector('#bus').textContent.includes('par.par')"), "device details: settings and data file")
    b.check(b.until("document.querySelector('#bus').textContent.includes('Module state')"), "device details: the module's state")
    b.check(b.until("document.querySelector('#bus').textContent.includes('127.0.1.1:35021') && document.querySelector('#bus').textContent.includes('listening')"), "device details: its own address and S/IP port")
    b.check(b.until("[...document.querySelectorAll('#bus pre')].some((x) => { try { return !!JSON.parse(x.textContent) && x.textContent.includes('127.0.1.1'); } catch (e) { return false; } })"), "device details: the DRIVE Connect connection file")
    b.check(b.js("return [...document.querySelectorAll('#bus button')].some((x) => x.textContent === 'Download' && x.title)"), "the connection file has a Download button")
    b.js("[...document.querySelectorAll('#bus h4')].find((x) => x.textContent === 'Network').scrollIntoView()")
    b.shot("network")
    widths = b.js("return [...document.querySelectorAll('#bus .ui-sec-btns .ui-btn')].map((x) => x.getBoundingClientRect().width)")
    b.check(len(set(round(w) for w in widths)) == 1, f"bus buttons all one width {widths}")
    b.js("window.scrollTo(0, 0)")
    b.shot("bus")
    b.check(not b.js("return [...document.querySelectorAll('button, input, a.ui-btn')].filter((e) => e.offsetParent && !e.title && !(e.closest('[title]'))).map((e) => e.outerHTML.slice(0, 80))"), "every control has a hover hint")
finally:
    b.close()
    code = b.finish()
sys.exit(code)
