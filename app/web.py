# SPDX-License-Identifier: MIT

"""REST API of ecat-sim under /ecat-sim/api/v1, and the UI from www/ (routing, errors, bodies, static files and the
active configuration's load/save hooks: app/framework/web.py).

  GET    /state                 app and serving state
  GET    /log?since=N           access log entries after number N (at most 2000)
  GET    /log/file              the whole access log file of this run (JSON lines)
  DELETE /log                   clear the log shown on the page (the file keeps everything)
  GET    /summary               calls per operation and node
  GET    /report                everything for the test in one JSON file (also saved next to the access log)
  GET    /image/<input|output>  process image variables with their values
  GET    /image/<from_devices|to_devices>   the machine side's signals (app/machine.py) with their values
  PUT    /image/<input|to_devices>   {"name", "value"}: set an input; one wired to a terminal is set there
  GET    /config, PATCH /config settings (cycle_ms: ms, or null = automatic)
  GET    /bus                   the bus (ENI source, devices) and its modules
  PUT    /bus                   {"eni_b64", "ini_b64"}: a new ENI (+ ini) for the bus      (rw.modules)
  PUT    /bus/source            {"source": "configuration" | "builtin"}: which bus to simulate     (rw.modules)
                                (an ENI downloaded by I/O Engineering arrives through the master's
                                fieldbus_config node and is saved with the master's configuration)
  PUT    /bus/state             {"state": "init"|"preop"|"safeop"|"op"}: the master's EtherCAT state (rw)
  PUT    /devices/<name>/ethercat-state   the same for one device (not above the master's)      (rw)
  GET    /mode                  simulated | hybrid | off, the port, the devices that can be simulated in hybrid mode
  PUT    /mode                  {"mode", "port", "simulated": [device names]}; only while ctrlX is in SERVICE   (rw.modules)
                                + "check": true = only say whether the choice is possible, in any state
  PUT    /modules               body = a .ecsm module file                                 (rw.modules)
  DELETE /modules/<name>        remove an uploaded module                                  (rw.modules)
  PATCH  /devices/<name>        {"module": name|""|null} (rw.modules), {"settings": {...}} (rw)
  PUT    /devices/<name>/data/<key>?file=<file name>   body = a data file (e.g. the drive's .par)   (rw)
  GET    /devices/<position>/state                     what the device's module reports

Permissions (package manifest scopes; rexroth-device.all.rwx allows everything):
  ecat-sim.web.r  read;  ecat-sim.web.rw  settings, device settings and data, process inputs;
  ecat-sim.web.rw.modules  ENI, modules and which module simulates which device.
"""

import base64
import json
import os

import app
from app.framework.web import ApiHandler, HttpError
from app.wasmhost import ModuleError

core = None          # set by main

SCOPE_ADMIN = "rexroth-device.all.rwx"
ACCESS = {
    "r": {SCOPE_ADMIN, "ecat-sim.web.r", "ecat-sim.web.rw", "ecat-sim.web.rw.modules"},
    "rw": {SCOPE_ADMIN, "ecat-sim.web.rw", "ecat-sim.web.rw.modules"},
    "modules": {SCOPE_ADMIN, "ecat-sim.web.rw.modules"},
}
MAX_UPLOAD = 64 * 1024 * 1024


def token_scopes(auth_header: str) -> set:
    """Scopes of the bearer token (not verified here: /ecat-sim/api is restricted, so the reverse proxy already
    refused invalid tokens)."""
    if not auth_header or not auth_header.lower().startswith("bearer "):
        return set()
    try:
        payload = auth_header.split()[1].split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return set(json.loads(base64.urlsafe_b64decode(payload)).get("scope", []))
    except (IndexError, ValueError):
        return set()


class RequestHandler(ApiHandler):
    BASE = "/" + app.NAME
    ROUTES = [
        ("GET", r"/state", "get_state"),
        ("GET", r"/log", "get_log"),
        ("GET", r"/log/file", "get_log_file"),
        ("DELETE", r"/log", "clear_log"),
        ("GET", r"/summary", "get_summary"),
        ("GET", r"/report", "get_report"),
        ("GET", r"/image/(input|output|from_devices|to_devices)", "get_image"),
        ("PUT", r"/image/(input|to_devices)", "put_input"),
        ("GET", r"/config", "get_config"),
        ("PATCH", r"/config", "patch_config"),
        ("GET", r"/bus", "get_bus"),
        ("PUT", r"/bus", "put_bus"),
        ("PUT", r"/bus/source", "put_bus_source"),
        ("PUT", r"/bus/state", "put_bus_state"),
        ("GET", r"/mode", "get_mode"),
        ("PUT", r"/mode", "put_mode"),
        ("PUT", r"/modules", "put_module"),
        ("DELETE", r"/modules/([^/]+)", "delete_module"),
        ("PATCH", r"/devices/([^/]+)", "patch_device"),
        ("PUT", r"/devices/([^/]+)/data/([^/]+)", "put_device_data"),
        ("GET", r"/devices/([^/]+)/data/([^/]+)", "get_device_data"),
        ("DELETE", r"/devices/([^/]+)/data/([^/]+)", "delete_device_data"),
        ("GET", r"/devices/(\d+)/state", "get_device_state"),
        ("PUT", r"/devices/([^/]+)/ethercat-state", "put_device_ethercat_state"),
    ]
    ERRORS = ((ModuleError, 400),)
    MAX_BODY = 16 * 1024 * 1024       # an ENI in base64 JSON (large buses: several MB)

    def need(self, access: str):
        if os.environ.get("SNAP_NAME") != app.NAME:
            return                                   # development mode: no ctrlX tokens
        if not ACCESS[access] & token_scopes(self.headers.get("Authorization")):
            raise HttpError(403, "missing permission, one of: " + ", ".join(sorted(ACCESS[access])))

    def get_bus(self):
        self.send_json(200, {"bus": core.bus_state(), "modules": core.sim.devices.state() if core.sim.devices else None})

    def put_bus(self):
        self.need("modules")
        d = self.read_json()
        try:
            eni = base64.b64decode(d.get("eni_b64") or "", validate=True)
            ini = base64.b64decode(d.get("ini_b64") or "", validate=True)
        except ValueError:
            raise HttpError(400, "eni_b64 / ini_b64 must be base64")
        self.send_json(200, core.put_eni(eni, ini))

    def put_bus_source(self):
        self.need("modules")
        src = self.read_json().get("source")
        if src not in ("configuration", "builtin"):
            raise HttpError(400, 'source must be "configuration" or "builtin"')
        self.send_json(200, core.set_bus_source(src))

    def put_bus_state(self):
        self.need("rw")
        self.send_json(200, core.request_state(self.new_state()))

    def put_device_ethercat_state(self, name):
        self.need("rw")
        self.send_json(200, core.request_state(self.new_state(), name))

    def new_state(self) -> str:
        state = self.read_json().get("state")
        if state not in ("init", "preop", "safeop", "op"):
            raise HttpError(400, 'state must be "init", "preop", "safeop" or "op"')
        return state

    def get_mode(self):
        self.send_json(200, core.mode_state())

    def put_mode(self):
        self.need("modules")
        d = self.read_json()
        self.send_json(200, core.set_mode(d.get("mode"), d.get("port"), d.get("simulated"), bool(d.get("check"))))

    def put_module(self):
        self.need("modules")
        self.send_json(200, core.put_module(self.read_body(MAX_UPLOAD)))

    def delete_module(self, name):
        self.need("modules")
        self.send_json(200, core.delete_module(name))

    def patch_device(self, name):
        d = self.read_json()
        self.need("modules" if "module" in d else "rw")
        self.send_json(200, core.put_device(name, d))

    def put_device_data(self, name, key):
        self.need("rw")
        self.send_json(200, core.put_device_data(name, key, self.q("file", key), self.read_body(MAX_UPLOAD)))

    def get_device_data(self, name, key):
        filename, data = core.get_device_data(name, key)
        self.send_file(data, filename)

    def delete_device_data(self, name, key):
        self.need("rw")
        self.send_json(200, core.delete_device_data(name, key))

    def get_device_state(self, pos):
        self.send_json(200, core.device_state(int(pos)))

    def get_state(self):
        self.send_json(200, core.state())

    def get_log(self):
        try:
            since = int(self.q("since", "0") or 0)
        except ValueError:
            raise HttpError(400, "since must be a number")
        self.send_json(200, {"total": core.sim.count, "entries": core.sim.log_since(since)})

    def get_log_file(self):
        if not os.path.exists(core.log_path):
            raise HttpError(404, "no accesses logged yet")
        with open(core.log_path, "rb") as f:
            self.send_file(f.read(), os.path.basename(core.log_path), "application/x-ndjson")

    def clear_log(self):
        self.need("rw")
        core.sim.clear_log()
        self.no_content()

    def get_report(self):
        r = core.report()
        body = json.dumps(r, indent=1).encode()
        self.send_file(body, os.path.basename(r["saved_as"]), "application/json")

    def get_summary(self):
        self.send_json(200, core.sim.summary())

    def get_image(self, area):
        if area not in core.sim.areas:
            raise HttpError(404, "no simulated device has such signals" if "devices" in area else f"no {area} area in the recording")
        self.send_json(200, core.sim.variables(area))

    def put_input(self, area):
        self.need("rw")
        d = self.read_json()
        name = d.get("name")
        if name not in core.sim.areas.get(area, {}).get("vars", {}):
            raise HttpError(404, f"no variable {name!r} in {area}")
        a = core.sim.set_input(name, d.get("value"))
        if a.result != "OK":
            raise HttpError(400, a.note or a.result)
        self.send_json(200, {"name": name, "value": d.get("value")})

    def get_config(self):
        self.send_json(200, core.config)

    def patch_config(self):
        self.need("rw")
        self.send_json(200, core.update_config(self.read_json()))

    def configuration_loaded(self):
        core.settings.reload_if_changed()
