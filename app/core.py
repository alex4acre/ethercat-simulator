# SPDX-License-Identifier: MIT

"""The app's state: settings (config.json in the app data of the active configuration), the simulated master
(app/sim.py) and, on a ctrlX, its Data Layer side (app/dlnodes.py).

The access log goes to <common>/logs/access-<start time>.jsonl (not into the configuration: it grows).
"""

import os
import threading
import time

from app.framework.appdata import JsonFile
from app.recording import Recording
from app.sim import Sim

DEFAULTS = {"cycle_ms": 4.0}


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
        self.sim = Sim(Recording(recording_path), self.log_path)
        self.dl = None                     # DlNodes on a ctrlX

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

    def state(self) -> dict:
        rec = self.sim.rec
        s = {"uptime_s": round(time.time() - self.started, 1), "connected": self.bus.is_connected(),
             "recording": {"file": os.path.basename(self.recording_path), "types": len(rec.types),
                           "nodes": len(rec.nodes), "slaves": len(rec.slaves), "soe": len(rec.soe),
                           "coe": len(rec.coe_entries)},
             "accesses": self.sim.count, "log_file": self.log_path, "cycle_ms": self.config["cycle_ms"],
             "served": self.dl.status if self.dl else None}
        return s

    def stop(self):
        if self.dl:
            self.dl.stop()
        self.sim.close()
