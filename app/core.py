# SPDX-License-Identifier: MIT

"""The app's state: settings (config.json in the app data of the active configuration), the simulated master
(app/sim.py) and, on a ctrlX, its Data Layer side (app/dlnodes.py).

The access log goes to <common>/logs/access-<start time>.jsonl (not into the configuration: it grows).
"""

import json
import os
import subprocess
import threading
import time

from app.framework.appdata import JsonFile
from app.recording import Recording
from app.sim import Sim

DEFAULTS = {"cycle_ms": 4.0}

# What the report reads from the rest of the ctrlX when it is made (MOTION's side of the axis profiles)
SNAPSHOT = ["axisprofile", "motion/state/opstate", "motion/axs", "motion/cfg"]
SNAPSHOT_MAX_NODES = 1500
SNAPSHOT_MAX_SECONDS = 15        # the report must come back while the page waits (0.1.1 took 56 s on the X3)


class ConfigError(ValueError):
    pass


def validate(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    for key, value in cfg.items():
        if key not in DEFAULTS:
            raise ConfigError(f"unknown setting {key!r}")
        out[key] = value
    c = out["cycle_ms"]
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not 1 <= c <= 100:
        raise ConfigError('"cycle_ms" must be a number from 1 to 100')
    out["cycle_ms"] = float(c)
    return out


class Core:

    def __init__(self, data_dir: str, bus, recording_path: str, log_dir: str, log=print):
        self.bus = bus
        self.log = log
        self.lock = threading.RLock()
        self.settings = JsonFile(os.path.join(data_dir, "config.json"), validate, log)
        self.started = time.time()
        self.recording_path = recording_path
        os.makedirs(log_dir, exist_ok=True)
        self.log_path = os.path.join(log_dir, time.strftime("access-%Y%m%d-%H%M%S.jsonl"))
        self.data_dir = data_dir
        self.eni_source, bus_model = self.load_bus()
        self.sim = Sim(Recording(recording_path), self.log_path, bus=bus_model, data_dir=data_dir,
                       builtin_dir=os.path.dirname(recording_path), app_log=log,
                       cache_dir=os.path.join(os.path.dirname(os.path.abspath(log_dir)), "compiled"))
        self.dl = None                     # DlNodes on a ctrlX
        self._plug = self.plug()

    def load_bus(self):
        """The bus: bus/eni.xml (+ eni.ini) in the app data, else the built-in .22 bus (app/data/default-eni.*).
        Returns (source text, Bus)."""
        from app.eni import Bus
        for folder, source in ((os.path.join(self.data_dir, "bus"), "uploaded ENI"),
                               (os.path.join(os.path.dirname(self.recording_path)), "built-in bus (X3 .22, XCS2)")):
            name = "eni" if source == "uploaded ENI" else "default-eni"
            xml = os.path.join(folder, name + ".xml")
            if os.path.exists(xml):
                ini = os.path.join(folder, name + ".ini")
                with open(xml, "rb") as f:
                    eni_bytes = f.read()
                ini_bytes = b""
                if os.path.exists(ini):
                    with open(ini, "rb") as f:
                        ini_bytes = f.read()
                try:
                    return source, Bus.parse(eni_bytes, ini_bytes)
                except Exception as e:
                    self.log(f"{xml}: {e}")
        return "recording only", None

    @property
    def config(self) -> dict:
        return self.settings.data

    def serve(self, system, provider):
        """Publish the simulated master on the Data Layer."""
        from app.dlnodes import DlNodes
        self.dl = DlNodes(self.sim, system, provider, log=self.log, cycle_ms=self.config["cycle_ms"])
        self.dl.start()

    def update_config(self, changes: dict) -> dict:
        cfg = self.settings.update(changes)
        if self.dl:
            self.dl.cycle_ms = cfg["cycle_ms"]
        return cfg

    def plug(self) -> str:
        """Whether the realtime plug (datalayer-shm) is connected: "connected", "not connected" or why unknown."""
        if os.environ.get("SNAP_NAME") != "ecat-sim":
            return "not in a snap (development mode)"
        try:
            r = subprocess.run(["snapctl", "is-connected", "datalayer-shm"], capture_output=True, timeout=5)
            return "connected" if r.returncode == 0 else "not connected"
        except Exception as e:
            return f"unknown ({e})"

    def snapshot(self, roots=SNAPSHOT, limit=SNAPSHOT_MAX_NODES, seconds=SNAPSHOT_MAX_SECONDS) -> dict:
        """path -> value (or {"error": ...}) of every node under roots, read now through the client; stops after
        limit nodes or seconds."""
        out, todo = {}, list(roots)
        end = time.monotonic() + seconds
        while todo and len(out) < limit and time.monotonic() < end:
            path = todo.pop(0)
            try:
                out[path] = self.bus.read(path)
            except Exception as e:
                out[path] = {"error": getattr(e, "code", "") or str(e)}
            try:
                todo.extend(f"{path}/{c}" for c in self.bus.browse(path))
            except Exception:
                pass
        if todo:
            out["(more)"] = f"stopped after {len(out)} nodes; {len(todo)} not read"
        return out

    def report(self) -> dict:
        """Everything the test needs in one file; also saved next to the access log."""
        sim = self.sim
        with sim.lock:
            written = {"nodes": dict(sim.written),
                       "soe": [{"pos": p, "idn": i, "data": list(d)} for (p, i), d in sim.soe_written.items()],
                       "coe": [{"pos": p, "index": i, "sub": s_, "data": list(d)}
                               for (p, i, s_), d in sim.sdo_written.items()]}
        accesses = []
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as f:
                accesses = collapse(json.loads(line) for line in f if line.strip())
        r = {"app": "ecat-sim", "version": os.environ.get("SNAP_VERSION", "dev") if os.environ.get("SNAP_NAME") == "ecat-sim" else "dev",
             "made": time.strftime("%Y-%m-%d %H:%M:%S"), "plug_datalayer_shm": self.plug(),
             "state": self.state(), "calls_per_node": sim.summary(), "written": written,
             "output_image": sim.variables("output") if "output" in sim.areas else [],
             "input_image": sim.variables("input") if "input" in sim.areas else [],
             "motion_snapshot": self.snapshot(), "accesses": accesses}
        path = self.log_path.replace("access-", "report-").replace(".jsonl", time.strftime("-%H%M%S.json"))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(r, f, indent=1)
        r["saved_as"] = path
        return r

    def state(self) -> dict:
        rec = self.sim.rec
        s = {"uptime_s": round(time.time() - self.started, 1), "connected": self.bus.is_connected(),
             "recording": {"file": os.path.basename(self.recording_path), "types": len(rec.types),
                           "nodes": len(rec.nodes), "slaves": len(rec.slaves), "soe": len(rec.soe),
                           "coe": len(rec.coe_entries)},
             "bus": self.bus_state(),
             "modules": self.sim.devices.state() if self.sim.devices else None,
             "accesses": self.sim.count, "log_file": self.log_path, "cycle_ms": self.config["cycle_ms"],
             "served": self.dl.status if self.dl else None, "plug": self._plug}
        return s

    def bus_state(self) -> dict:
        m = self.sim.master
        if not m:
            return {"source": self.eni_source, "devices": []}
        return {"source": self.eni_source, "cycle_us": m.bus.cycle_us, "input_bytes": m.in_size,
                "output_bytes": m.out_size,
                "devices": [{"position": d.position, "address": d.phys_addr, "name": d.name,
                             "vendor_id": d.identity.get("vendorId"), "product_code": d.identity.get("productCode"),
                             "protocols": d.protocols, "recorded": d.position in self.sim.rec_pos}
                            for d in m.bus.devices]}

    def stop(self):
        if self.dl:
            self.dl.stop()
        self.sim.close()


def collapse(entries) -> list:
    """Accesses with repeats folded: an access equal to the one before it (op, path, args, result, answer) becomes
    "repeat": n and "t_last" on that one (MOTION polls one node thousands of times; 0.1.1's report was 10 MB)."""
    out, key = [], None
    for e in entries:
        k = (e.get("op"), e.get("path"), json.dumps(e.get("args"), sort_keys=True), e.get("result"), e.get("answer"))
        if out and k == key:
            out[-1]["repeat"] = out[-1].get("repeat", 1) + 1
            out[-1]["t_last"] = e.get("t")
        else:
            out.append(e)
            key = k
    return out
