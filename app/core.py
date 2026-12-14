# SPDX-License-Identifier: MIT

"""The app's state: settings (config.json in the app data of the active configuration), the simulated master
(app/sim.py) and, on a ctrlX, its Data Layer side (app/dlnodes.py).

Modes (set_mode):
  simulated  stands in for the EtherCAT master app: its nodes and realtime areas, every device simulated
  hybrid     the real master runs; the devices chosen as simulated answer on a network port, behind the real ones (app/line.py)
  off        nothing on the Data Layer but the app's own nodes, no scheduler task, no port

The access log goes to <common>/logs/access-<start time>.jsonl (not into the configuration: it grows).
"""

import glob
import json
import os
import re
import socket
import subprocess
import threading
import time

from app import coe, line, rtbundle
from app.framework.appdata import JsonFile, file_id
from app.recording import Recording
from app.sim import Sim

# cycle_ms None: automatic, the cycle time of the scheduler task MOTION runs in (else the ENI's)
# mode "": a configuration from before 0.9.0, which always simulated
DEFAULTS = {"cycle_ms": None, "bus_source": "configuration", "mode": "", "port": "XF10"}
MODES = ("simulated", "hybrid", "off")
MASTER_PORTS = ("XF50",)                     # the EtherCAT master's own
MASTER_STATE = "fieldbuses/ethercat/master/instances/ethercatmaster/admin/fieldbus_status/master_state"
TASK = "ctrlXAutomation"
TASK_NODE = f"scheduler/tasks/{TASK}/properties"          # {"cycletime": µs, ...}
CYCLE_MIN, CYCLE_MAX = 1.0, 100.0
BUS_SOURCES = ("configuration", "builtin")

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
    if c is not None:
        if isinstance(c, bool) or not isinstance(c, (int, float)) or not CYCLE_MIN <= c <= CYCLE_MAX:
            raise ConfigError('"cycle_ms" must be a number from 1 to 100, or null for automatic')
        out["cycle_ms"] = float(c)
    if out["bus_source"] not in BUS_SOURCES:
        raise ConfigError('"bus_source" must be "configuration" or "builtin"')
    if out["mode"] not in ("",) + MODES:
        raise ConfigError('"mode" must be "simulated", "hybrid" or "off"')
    if not isinstance(out["port"], str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,15}", out["port"]):
        raise ConfigError('"port" must be the name of a network port, e.g. XF10')
    if out["port"] in MASTER_PORTS:
        raise ConfigError(f'{out["port"]} is the EtherCAT master\'s port')
    return out


class Core:
    BOOT_WAIT, STUCK_AFTER = 15, 30        # s

    def __init__(self, data_dir: str, bus, recording_path: str, log_dir: str, log=print, first_mode: str = "simulated"):
        """first_mode: the mode of a new installation."""
        self.bus = bus
        self.log = log
        self.lock = threading.RLock()
        self.cycle = {"ms": 4.0, "source": "", "task_ms": None, "warning": ""}     # update_cycle()
        self.settings = JsonFile(os.path.join(data_dir, "config.json"), validate, log)
        self.started = time.time()
        self.recording_path = recording_path
        os.makedirs(log_dir, exist_ok=True)
        if not self.config["mode"]:
            self.settings.update({"mode": "simulated" if glob.glob(os.path.join(log_dir, "access-*.jsonl")) else first_mode})
        self.mode_error = ""               # why the mode doesn't work
        self._configured = (None, None)    # (file id, Bus) of the master's ENI
        now = time.monotonic()             # _watch_master()
        self._boot_done, self.master_stuck, self._frames, self._frames_at, self._answers_since, self._init_since = False, False, 0, now - 9, now, now
        self.log_path = os.path.join(log_dir, time.strftime("access-%Y%m%d-%H%M%S.jsonl"))
        self.data_dir = data_dir
        self.builtin_dir = os.path.dirname(recording_path)
        self.cache_dir = os.path.join(os.path.dirname(os.path.abspath(log_dir)), "compiled")
        self.recording = Recording(recording_path)
        # where the EtherCAT master keeps its configuration in the active configuration (I/O Engineering downloads
        # end up there); ecat-sim reads and writes the same files, so the bus stays when switching to the master
        self.master_cfg_dir = os.path.join(os.path.dirname(os.path.abspath(data_dir)), "comm.ethercat.master",
                                           "config", "ethercatmaster")
        self.dl = None                     # DlNodes on a ctrlX
        self._served_on = None             # (system, provider) once serve() ran
        self.sim = self._make_sim()
        self._plug = self.plug()

    def _make_sim(self):
        self.eni_source, bus_model = self.load_bus()
        self.mode_error, hybrid = "", None
        self._bus_file = file_id(self._bus_path())
        if self.mode == "hybrid":
            hybrid = self.simulated_names()
            self.mode_error = line.check(bus_model, hybrid) if bus_model else "the EtherCAT master has no configuration (ENI)"
            if not self.mode_error and self._served_on and not rtbundle.rt:
                self.mode_error = f"needs the realtime bundle: {rtbundle.error}"
        if self.mode == "off" or self.mode_error:          # the bus is only shown
            return Sim(self.recording, self.log_path, bus=bus_model)
        sim = Sim(self.recording, self.log_path, bus=bus_model, data_dir=self.data_dir, builtin_dir=self.builtin_dir,
                  app_log=self.log, cache_dir=self.cache_dir, hybrid=hybrid)
        sim.on_download = self._downloaded
        sim.on_restart = lambda: threading.Thread(target=self._restart_later, name="bus-restart", daemon=True).start()
        if sim.devices:
            sim.devices.listen(sim.lock)
        return sim

    def _downloaded(self, eni: bytes, ini: bytes) -> str:
        """An ENI written to the master's fieldbus_config (I/O Engineering, io-config): saved where the master keeps
        it; applied when the master is asked for Op."""
        try:
            self.save_eni(eni, ini)
            if self.config["bus_source"] != "configuration":
                self.settings.update({"bus_source": "configuration"})
            return ""
        except OSError as e:
            return str(e)

    def _restart_later(self):
        time.sleep(0.3)                    # let the master_state answer go out first
        try:
            self.restart("ENI downloaded to the master")
        except Exception as e:
            self.log(f"Restart after the download failed: {e}")

    def restart(self, why: str):
        """Build the bus and its devices again (new ENI, module, data file): like the real master reading a new
        configuration, the master's nodes and areas go away for a moment."""
        with self.lock:
            self.log(f"Restarting the simulated bus: {why}")
            if self.dl:
                self.dl.stop()
                self.dl = None
            old = self.sim
            old.close()
            self.sim = self._make_sim()
            with old.lock:                     # the access log goes on (page, counts, report)
                self.sim.entries, self.sim.count, self.sim.counts = old.entries, old.count, old.counts
            if self._served_on:
                self.serve(*self._served_on)
            return self.bus_state()

    def load_bus(self):
        """The bus, first found of: the EtherCAT master's configuration in the active configuration
        (comm.ethercat.master/config/ethercatmaster/ethercat.xml + .ini), ecat-sim's own bus/eni.xml (0.2.0 page
        uploads), the built-in .22 bus (app/data/default-eni.*); setting bus_source "builtin" skips the first two.
        Returns (source text, Bus)."""
        from app.eni import Bus
        candidates = [(self.builtin_dir, "default-eni", "built-in bus (X3 .22, XCS2)")]
        if self.mode == "hybrid":
            candidates = [(self.master_cfg_dir, "ethercat", "active configuration (EtherCAT master's ethercat.xml)")]
        elif self.config.get("bus_source", "configuration") == "configuration":
            candidates[:0] = [(self.master_cfg_dir, "ethercat", "active configuration (EtherCAT master's ethercat.xml)"),
                              (os.path.join(self.data_dir, "bus"), "eni", "uploaded ENI (0.2.0)")]
        for folder, name, source in candidates:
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
        """Publish the simulated master on the Data Layer, or answer the real one (hybrid)."""
        from app.dlnodes import DlNodes
        first, self._served_on = self._served_on is None, (system, provider)
        if first and self.mode == "hybrid" and not rtbundle.rt:
            self.mode_error = f"needs the realtime bundle: {rtbundle.error}"
        args = {"log": self.log, "cycle_ms": self.update_cycle()["ms"]}
        if self.mode == "off" or self.mode_error:
            if self.mode_error:
                self.log(f"Hybrid mode doesn't work: {self.mode_error}")
            rtbundle.idle()
            return
        if self.mode == "hybrid":
            self.dl = rtbundle.Hybrid(self.sim, system, provider, bus=self.bus, port=self.config["port"], **args)
            self.dl.start()
            return
        if rtbundle.rt:
            rtbundle.port_off()
        self.dl = rtbundle.Nodes(self.sim, system, provider, bus=self.bus, **args) if rtbundle.rt else \
            DlNodes(self.sim, system, provider, **args)
        self.dl.start()

    def check_realtime(self):
        """Every second: the bundle came later than the app, or the automation core was restarted and knows
        nothing of the bus any more. Both build the bus again, there."""
        if not self._served_on:
            return
        if not rtbundle.rt:
            if rtbundle.connect(self._served_on[0]):
                self._boot_done = False
                self.restart("the realtime bundle is there now")
            return
        if self.mode == "hybrid" and file_id(self._bus_path()) != self._bus_file:
            self.restart("the EtherCAT master has a new configuration")
        elif getattr(self.dl, "lost", False):
            self._boot_done = False
            self.restart("the automation core was restarted")
        self._watch_master()

    def _watch_master(self):
        """Hybrid mode, every second. (a) When ctrlX starts, the scheduler waits for the bus before OPERATING; it is let go on when the
        master is in OP, or BOOT_WAIT s after the line answers (rt.cpp ends the wait after 60 s in any case). (b) After the line was
        away for a while (update of this app) the master can stay in Init for good, although it sees every device again; only a
        restart of the EtherCAT Master app helps: the page offers it."""
        now, state, line_ = time.monotonic(), {}, self.dl.status.get("hybrid") or {} if self.dl else {}
        if line_.get("frames", 0) != self._frames:
            self._frames, self._frames_at = line_.get("frames", 0), now
        if self.mode == "hybrid" and not self.mode_error:
            try:
                state = self.bus.read(MASTER_STATE)["response"]
            except Exception:
                pass
        if now - self._frames_at > 3:
            self._answers_since = now
        if not self._boot_done:
            up = state.get("currentState") == "op"
            if self.mode != "hybrid" or self.mode_error or up or now - self._answers_since > self.BOOT_WAIT:
                try:
                    self._boot_done, said = True, rtbundle.rt.release_boot()
                    if said == "released":
                        self.log("ctrlX may go on starting: " + ("the bus is in OP" if up else "not waiting any longer" if self.mode == "hybrid" else "no line to wait for"))
                    elif said.startswith("failed"):
                        self.log(f"ctrlX doesn't wait for the simulated bus when it starts ({said})")
                except Exception as e:
                    self.log(f"wait at the start of ctrlX: {e}")
        if not (state.get("requestedState") == "op" and state.get("currentState") == "init"):
            self._init_since = now
        self.master_stuck = min(now - self._init_since, now - self._answers_since) > self.STUCK_AFTER

    def update_config(self, changes: dict) -> dict:
        cfg = self.settings.update(changes)
        self.update_cycle()
        if "cycle_ms" in changes and hasattr(self.dl, "arm"):
            self.dl.arm()                      # the devices run again if their cycle took too long before
        return cfg

    def update_cycle(self) -> dict:
        """Work out the cycle time and give it to the running loop; also called every few seconds, as the scheduler's
        cycle time can change at any time. {"ms", "source": "setting"|"scheduler"|"eni", "task_ms", "warning"}."""
        try:
            us = self.bus.read(TASK_NODE)["cycletime"]
            task_ms = us / 1000.0 if us > 0 else None
        except Exception:                          # not readable (yet): the ENI's
            task_ms = None
        if self.mode == "hybrid":                  # the devices at the bus cycle; the task answers frames more often
            bus = self.sim.master.bus if self.sim.master else None
            self.cycle = {"ms": (bus.cycle_us if bus and bus.cycle_us else 4000) / 1000.0, "source": "eni", "task_ms": task_ms, "warning": ""}
            return self.cycle
        setting, warning = self.config["cycle_ms"], ""
        if setting is not None:
            ms, source = setting, "setting"
        elif task_ms is not None:
            ms, source = min(max(task_ms, CYCLE_MIN), CYCLE_MAX), "scheduler"
        else:
            master = self.sim.master
            ms = master.bus.cycle_us / 1000.0 if master and master.bus.cycle_us else 4.0
            ms, source = min(max(ms, CYCLE_MIN), CYCLE_MAX), "eni"
        if task_ms is not None and abs(ms - task_ms) > 1e-6:
            warning = f"The scheduler task {TASK} runs every {task_ms:g} ms, the simulator every {ms:g} ms"
        if (ms, source, warning) != (self.cycle["ms"], self.cycle["source"], self.cycle["warning"]):
            self.log(f"Cycle time {ms:g} ms ({source})" + (f". {warning}" if warning else ""))
        self.cycle = {"ms": ms, "source": source, "task_ms": task_ms, "warning": warning}
        if self.dl:
            self.dl.cycle_ms = ms
        return self.cycle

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
             "from_devices": sim.variables("from_devices") if "from_devices" in sim.areas else [],
             "to_devices": sim.variables("to_devices") if "to_devices" in sim.areas else [],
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
             "mode": self.mode_state(), "bus": self.bus_state(),
             "modules": self.sim.devices.state() if self.sim.devices else None,
             "accesses": self.sim.count, "log_file": self.log_path, "cycle_ms": self.config["cycle_ms"],
             "cycle": {**self.cycle, "trigger": self.dl.status.get("trigger", "timer") if self.dl else "timer",
                       "trigger_error": self.dl.status.get("trigger_error", rtbundle.error) if self.dl else rtbundle.error,
                       "watchdog": self.dl.status.get("watchdog", "") if self.dl else "",
                       "halted": self.dl.status.get("halted", "") if self.dl else "",
                       "tripped": bool(self.dl and self.dl.status.get("tripped"))},
             "served": self.dl.status if self.dl else None, "plug": self._plug}
        return s

    # --- the mode ----------------------------------------------------------------------------------------------

    @property
    def mode(self) -> str:
        return self.config["mode"] or "simulated"

    def _bus_path(self) -> str:
        return os.path.join(self.master_cfg_dir, "ethercat.xml")

    def configured_bus(self):
        """The bus the real master runs (its ENI in the active configuration), or None."""
        from app.eni import Bus
        now = file_id(self._bus_path())
        if now != self._configured[0]:
            bus = None
            try:
                with open(self._bus_path(), "rb") as f:
                    bus = Bus.parse(f.read())
            except FileNotFoundError:
                pass
            except Exception as e:
                self.log(f"{self._bus_path()}: {e}")
            self._configured = (now, bus)
        return self._configured[1]

    def simulated_names(self) -> list:
        """The devices chosen as simulated for the hybrid mode."""
        return [n for n, d in self._devices_json().items() if isinstance(d, dict) and d.get("hybrid")]

    def ports(self) -> list:
        try:
            names = [n for _, n in socket.if_nameindex()]
        except OSError:
            names = []
        names = sorted(n for n in names if n != "lo" and n not in MASTER_PORTS and not n.startswith(("veth", "docker")))
        return names if self.config["port"] in names else [self.config["port"]] + names

    def mode_state(self) -> dict:
        bus, chosen = self.configured_bus(), set(self.simulated_names())
        refused = self.mode == "simulated" and self.dl and MASTER_STATE in self.dl.status.get("rejected", [])
        return {"mode": self.mode, "error": self.mode_error or ("another app has the EtherCAT master's nodes: the EtherCAT Master app must be disabled in this mode" if refused else ""),
                "port": self.config["port"], "ports": self.ports(), "line": self.dl.status.get("hybrid") if self.dl else None,
                "halted": self.dl.status.get("halted", "") if self.dl else "", "master_stuck": self.master_stuck,
                "devices": [{"name": d.name, "position": d.position, "address": d.phys_addr, "simulated": d.name in chosen, "why_not": line.why_not(d),
                             "drive": bool(d.dc or "SoE" in d.protocols)}
                            for d in (bus.devices if bus else [])]}

    def set_mode(self, mode: str, port: str = None, simulated: list = None, check: bool = False) -> dict:
        """Only while ctrlX is in SERVICE: the scheduler task comes, goes or gets another cycle time.
        check: only say whether this choice is possible (ValueError: why not), in any state of ctrlX."""
        if mode not in MODES:
            raise ValueError('mode must be "simulated", "hybrid" or "off"')
        names = self.simulated_names() if simulated is None else simulated
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("simulated must be a list of device names")
        cfg = validate({**self.config, "mode": mode, "port": port or self.config["port"]})
        if mode == "hybrid":
            bus = self.configured_bus()
            problem = line.check(bus, names) if bus else "the EtherCAT master has no configuration (ENI) yet: download one with I/O Engineering or I/O Configurator"
            if problem:
                raise ValueError(problem)
            if self._served_on and not rtbundle.rt:
                raise ValueError(f"the hybrid mode needs the realtime bundle: {rtbundle.error}")
        if check:
            return self.mode_state()
        try:
            state = self.bus.read("scheduler/admin/state")["state"]
        except Exception:
            state = "SERVICE"                      # development mode, or an older ctrlX without this node
        if state != "SERVICE":
            raise ValueError(f"ctrlX must be in SERVICE to change the mode (it is in {state})")
        if simulated is not None:
            devices = self._devices_json()
            for n in set(devices) | set(names):
                entry = devices.setdefault(n, {})
                entry.pop("hybrid", None)
                if n in names:
                    entry["hybrid"] = True
            _write(os.path.join(self.data_dir, "devices.json"), json.dumps({n: d for n, d in devices.items() if d}, indent=1).encode())
        self.settings.update({"mode": cfg["mode"], "port": cfg["port"]})
        self.restart(f"mode {mode}")
        return self.mode_state()

    # --- bus file, modules, devices (app data; each change restarts the bus) ---------------------------------

    def save_eni(self, eni: bytes, ini: bytes = b""):
        """Write the ENI (+ ini) where the EtherCAT master keeps it; the files there before go to bus-backup/."""
        os.makedirs(self.master_cfg_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for name in ("ethercat.xml", "ethercat.ini"):
            old = os.path.join(self.master_cfg_dir, name)
            if os.path.exists(old):
                backup = os.path.join(self.data_dir, "bus-backup")
                os.makedirs(backup, exist_ok=True)
                with open(old, "rb") as f:
                    _write(os.path.join(backup, f"{stamp}-{name}"), f.read())
        _write(os.path.join(self.master_cfg_dir, "ethercat.xml"), eni)
        if ini:
            _write(os.path.join(self.master_cfg_dir, "ethercat.ini"), ini)

    def put_eni(self, eni: bytes, ini: bytes = b"") -> dict:
        from app.eni import Bus
        if self.mode != "simulated":
            raise ValueError("the real EtherCAT master has the bus: download the ENI to it with I/O Engineering or I/O Configurator")
        try:
            bus = Bus.parse(eni, ini)
        except Exception as e:
            raise ValueError(f"not an ENI file: {e}")
        if not bus.devices:
            raise ValueError("the ENI has no devices")
        self.save_eni(eni, ini)
        self.settings.update({"bus_source": "configuration"})
        return self.restart(f"new ENI with {len(bus.devices)} devices")

    def set_bus_source(self, source: str) -> dict:
        """"builtin": simulate the built-in bus (nothing is deleted); "configuration": the master's ENI again."""
        self.settings.update({"bus_source": source})
        return self.restart(f"bus source: {source}")

    def put_module(self, data: bytes) -> dict:
        from app import wasmhost
        folder = os.path.join(self.data_dir, "modules")
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, ".upload.ecsm")
        _write(tmp, data)
        try:
            pkg = wasmhost.Package(tmp)
            wasmhost.Host(self.cache_dir).compile(pkg)        # refuse what does not compile or needs other imports
        except wasmhost.ModuleError:
            os.remove(tmp)
            raise
        for old in os.listdir(folder):
            if old.endswith(".ecsm") and old.rsplit("-", 1)[0] == pkg.name:
                os.remove(os.path.join(folder, old))
        os.replace(tmp, os.path.join(folder, f"{pkg.name}-{pkg.version}.ecsm"))
        self.restart(f"module {pkg.name} {pkg.version} uploaded")
        return {"name": pkg.name, "version": pkg.version}

    def delete_module(self, name: str) -> dict:
        folder = os.path.join(self.data_dir, "modules")
        gone = [f for f in (os.listdir(folder) if os.path.isdir(folder) else [])
                if f.endswith(".ecsm") and f.rsplit("-", 1)[0] == name]
        if not gone:
            raise KeyError(f"no uploaded module {name!r} (built-in modules cannot be removed)")
        for f in gone:
            os.remove(os.path.join(folder, f))
        return self.restart(f"module {name} removed")

    def _devices_json(self) -> dict:
        try:
            with open(os.path.join(self.data_dir, "devices.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def put_device(self, name: str, changes: dict) -> dict:
        """{"module": name | "" (none) | null (automatic), "settings": {...}}: module changes restart the bus,
        settings go to the running module at once."""
        devs = self.sim.devices
        run = next((r for r in devs.runs if r.device.name == name), None) if devs else None
        if run is None:
            raise KeyError(f"no device {name!r} on the bus")
        cfg = self._devices_json()
        entry = cfg.setdefault(name, {})
        restart = False
        if "module" in changes:
            m = changes["module"]
            if m is None:
                entry.pop("module", None)
            elif m != "" and not any(p.name == m for p in devs.packages):
                raise ValueError(f"module {m!r} is not installed")
            else:
                entry["module"] = m
            restart = True
        if "settings" in changes:
            new = changes["settings"]
            if not isinstance(new, dict):
                raise ValueError("settings must be an object")
            known = {s["key"]: s for s in (run.pkg.manifest.get("settings") or [])} if run.pkg else {}
            for k, v in new.items():
                if k not in known:
                    raise ValueError(f"{name}: no setting {k!r}")
                t = known[k].get("type")
                if t == "bool" and not isinstance(v, bool) or t in ("float", "int") and (isinstance(v, bool) or not isinstance(v, (int, float))):
                    raise ValueError(f"{k}: a {t} is expected")
                if t == "text" and (not isinstance(v, str) or len(v) > 200):
                    raise ValueError(f"{k}: a text of up to 200 characters is expected")
            if run.inst and run.status == "running" and not restart:
                with self.sim.lock:                        # not while the bus cycle runs the same module
                    run.inst.settings(new)                 # the module may refuse (ModuleError -> 400)
            run.settings.update(new)
            entry.setdefault("settings", {}).update(new)
        _write(os.path.join(self.data_dir, "devices.json"), json.dumps(cfg, indent=1).encode())
        if restart:
            self.restart(f"{name}: module {entry.get('module', 'automatic')!r}")
        return next(r.info() for r in self.sim.devices.runs if r.device.name == name)

    def _data_run(self, name: str, key: str):
        """(device run, the module's data entry) for a device's data file."""
        devs = self.sim.devices
        run = next((r for r in devs.runs if r.device.name == name), None) if devs else None
        if run is None or not run.pkg:
            raise KeyError(f"no device {name!r} with a module")
        if not run.data_spec(key):
            raise KeyError(f"module {run.pkg.name} has no data {key!r}")
        return run, run.data_spec(key)

    def get_device_data(self, name: str, key: str):
        """(file name, bytes) of the data file a device uses, to download it."""
        run, _ = self._data_run(name, key)
        path = run.data_files.get(key)
        if not path:
            raise KeyError(f"{name} has no {key} file")
        with open(path, "rb") as f:
            return f"{name}-{os.path.basename(path)}", f.read()

    def delete_device_data(self, name: str, key: str) -> dict:
        """Remove an uploaded data file of a device; a built-in one is used again."""
        run, spec = self._data_run(name, key)
        path = run.data_files.get(key, "")
        folder = os.path.join(self.data_dir, "devices", name)
        if os.path.dirname(path) != folder:
            raise KeyError(f"{name} has no uploaded {key} file")
        os.remove(path)
        self.restart(f"{name}: {key} file removed")
        return next(r.info() for r in self.sim.devices.runs if r.device.name == name)

    def put_device_data(self, name: str, key: str, filename: str, data: bytes) -> dict:
        run, spec = self._data_run(name, key)
        ext = os.path.splitext(filename)[1].lower()
        if spec.get("types") and ext not in [t.lower() for t in spec["types"]]:
            raise ValueError(f"{spec.get('title', key)}: a {', '.join(spec['types'])} file is expected")
        if "/" in name or name.startswith("."):
            raise ValueError("bad device name")
        if spec.get("kind") == "coe":              # an ESI becomes the device's parameter file; that is what is kept
            d = run.device
            if "CoE" not in d.protocols:
                raise ValueError(f"{name} has no CoE: its mailbox protocols in the ENI are {', '.join(d.protocols) or 'none'}")
            if ext == ".xml":
                params = coe.from_esi(data, d.identity, filename)
                coe.add_startup(params, coe.startup(d.coe_init))
                data = coe.dump(params)
            coe.load(data, d.identity)
            ext = ".json"
        folder = os.path.join(self.data_dir, "devices", name)
        os.makedirs(folder, exist_ok=True)
        for old in os.listdir(folder):
            if old.startswith(key + "."):
                os.remove(os.path.join(folder, old))
        _write(os.path.join(folder, key + ext), data)
        self.restart(f"{name}: {key} file {filename}")
        return next(r.info() for r in self.sim.devices.runs if r.device.name == name)

    def device_state(self, pos: int):
        if not self.sim.devices:
            raise KeyError("no device modules")
        with self.sim.lock:                # not while the bus cycle runs the same module
            return self.sim.devices.device_state(pos)

    def request_state(self, new: str, name: str = None) -> dict:
        """The master's EtherCAT state, or one device's (name), as a write to the Data Layer node would change it."""
        if self.mode != "simulated":
            raise ValueError("the real EtherCAT master decides the states")
        sim, pos = self.sim, None
        if name is not None:
            pos = next((d.position for d in (sim.master.bus.devices if sim.master else []) if d.name == name), None)
            if pos is None:
                raise KeyError(f"no device {name!r} on the bus")
        a = sim.request_state(new, pos)
        if a.result != "OK":
            raise ValueError(a.note)
        return self.bus_state()

    def bus_state(self) -> dict:
        m = self.sim.master
        state = self.sim.state["currentState"]
        if self.mode != "simulated":
            try:
                state = self.bus.read(MASTER_STATE)["response"]["currentState"]
            except Exception:
                state = ""
        if not m:
            return {"source": self.eni_source, "state": self.sim.state["currentState"], "devices": []}
        return {"source": self.eni_source, "state": state, "cycle_us": m.bus.cycle_us, "input_bytes": m.in_size,
                "output_bytes": m.out_size,
                "devices": [{"position": d.position, "address": d.phys_addr, "name": d.name,
                             "vendor_id": d.identity.get("vendorId"), "product_code": d.identity.get("productCode"),
                             "protocols": d.protocols, "al": self.sim.al.get(d.position, None if self.mode != "simulated" else 8), "recorded": d.position in self.sim.rec_pos}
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


def _write(path: str, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
