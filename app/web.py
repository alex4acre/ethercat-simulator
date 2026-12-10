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
  PUT    /image/input           {"name", "value"}: set an input variable (e.g. a drive's status word)
  GET    /config, PATCH /config settings (cycle_ms)
"""

import json
import os

import app
from app.framework.web import ApiHandler, HttpError

core = None          # set by main


class RequestHandler(ApiHandler):
    BASE = "/" + app.NAME
    ROUTES = [
        ("GET", r"/state", "get_state"),
        ("GET", r"/log", "get_log"),
        ("GET", r"/log/file", "get_log_file"),
        ("DELETE", r"/log", "clear_log"),
        ("GET", r"/summary", "get_summary"),
        ("GET", r"/report", "get_report"),
        ("GET", r"/image/(input|output)", "get_image"),
        ("PUT", r"/image/input", "put_input"),
        ("GET", r"/config", "get_config"),
        ("PATCH", r"/config", "patch_config"),
    ]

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
            raise HttpError(404, f"no {area} area in the recording")
        self.send_json(200, core.sim.variables(area))

    def put_input(self):
        d = self.read_json()
        name = d.get("name")
        if "input" not in core.sim.areas or name not in core.sim.areas["input"]["vars"]:
            raise HttpError(404, f"no input variable {name!r}")
        from app.sim import RT
        a = core.sim.write(RT + "input/data/" + name, d.get("value"))
        if a.result != "OK":
            raise HttpError(400, a.note or a.result)
        self.send_json(200, {"name": name, "value": d.get("value")})

    def get_config(self):
        self.send_json(200, core.config)

    def patch_config(self):
        self.send_json(200, core.update_config(self.read_json()))

    def configuration_loaded(self):
        core.settings.reload_if_changed()
