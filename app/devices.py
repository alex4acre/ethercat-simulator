# SPDX-License-Identifier: MIT

"""The bus devices and their modules (docs/design-0.2.md §4.2, §6).

For each ENI device: the module that fits it best (or the one assigned on the page), its settings and data files,
one module instance - all made before the bus goes to OP. Then:
  cycle()                          every bus cycle: all devices in one native call (app/wasmhost.py CycleLoop)
  listen(lock)                     opens the TCP ports the modules declare (app/devnet.py)
  mailbox(pos, protocol, op, req)  an SoE/CoE call for a device -> {"response": ...} / {"error": ...} / None (no
                                   module for this protocol: the caller answers it the old way)

Storage (app data of the active configuration):
  devices.json                         {"<device name>": {"module": "<name>", "settings": {...}}}  (optional)
  devices/<device name>/<key>.<ext>    the device's data files (e.g. par.par for soe-servo's "par")
Built-in: app/data/modules/*.ecsm, app/data/devices/<device name>/ (the .22 bus defaults).
"""

import base64
import glob
import json
import os

from app import coe, devnet, machine, rtbundle, wasmhost

STATES = {"INIT": 1, "PREOP": 2, "SAFEOP": 4, "OP": 8}
UP = [1, 2, 4, 8]


def steps(frm: int, to: int) -> list:
    """The single EtherCAT state changes from one state to another: Op -> Init is (8,4) (4,2) (2,1). Bootstrap (3) is
    entered from and left to Init; the modules don't see it."""
    i, j = UP.index(1 if frm == 3 else frm), UP.index(1 if to == 3 else to)
    return [(UP[k], UP[k + 1]) for k in range(i, j)] if j > i else [(UP[k], UP[k - 1]) for k in range(i, j, -1)]


class DeviceRun:
    """One device on the bus and what simulates it."""

    def __init__(self, device):
        self.device = device
        self.pkg = None
        self.inst = None
        self.settings = {}
        self._data_info = {}
        self.data_files = {}          # key -> path
        self.data_errors = {}         # key -> why an optional data file is not used
        self.status = "no module"     # "running" | "failed" | "no module" | "not started"
        self.error = ""
        self.log = []                 # the module's log lines (last 200)
        self.al = 8                   # its EtherCAT state (1 Init, 2 PreOp, 3 Bootstrap, 4 SafeOp, 8 Op)
        self.net = []                 # devnet.Port: the TCP ports the core opened for the module

    def info(self) -> dict:
        d = self.device
        return {"position": d.position, "address": d.phys_addr, "name": d.name, "identity": d.identity,
                "protocols": d.protocols, "module": f"{self.pkg.name} {self.pkg.version}" if self.pkg else "",
                "status": self.status, "error": self.error, "al": self.al, "settings": self.settings,
                "data": {k: os.path.basename(p) for k, p in self.data_files.items()},
                "data_info": {k: self.data_info(k) for k in self.data_files}, "data_errors": self.data_errors, "net": [p.info() for p in self.net],
                "log": self.log[-20:]}

    def data_spec(self, key) -> dict:
        return next((s for s in (self.pkg.manifest.get("data") or [] if self.pkg else []) if s["key"] == key), None) or {}

    def data_info(self, key) -> dict:
        """Where a parameter file comes from (kind "coe"), read once."""
        if self.data_spec(key).get("kind") != "coe":
            return {}
        if key not in self._data_info:
            try:
                with open(self.data_files[key], "rb") as f:
                    d = json.load(f)
                self._data_info[key] = {"source": str(d.get("source", "")), "note": str(d.get("note", "")), "objects": len(d["objects"])}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self._data_info[key] = {}
        return self._data_info[key]


class DeviceSet:

    def __init__(self, master, images: dict, data_dir: str = None, builtin_dir: str = None, log=print,
                 cache_dir: str = None, only=None):
        """only: the names of the simulated devices in hybrid mode (None: all). They start in Init; the real master
        takes them up (app/line.py)."""
        self.master, self.bus, self.images, self.log = master, master.bus, images, log
        self.only = None if only is None else set(only)
        self.data_dir, self.builtin_dir = data_dir, builtin_dir
        self.runs = [DeviceRun(d) for d in self.bus.devices]
        for run in self.runs if only is not None else []:
            run.al = 1
            if run.device.name not in self.only:
                run.status = "real"
        self.packages = []
        self.host = None
        self.loop = None
        self.areas = {}               # the machine side (app/machine.py); its images are added to images
        self.pull = {}                # position -> (Instance, offset): terminals copied after a state change
        self.error = ""
        if not wasmhost.available():
            self.error = "wasmtime is not available: devices run without modules"
            return
        # compiled machine code: not in the configuration (it is per machine and wasmtime version)
        cache = cache_dir or os.path.join(os.environ.get("SNAP_COMMON") or os.path.expanduser("~/.cache"),
                                          "ecat-sim-compiled")
        try:
            self.host = (rtbundle if rtbundle.rt else wasmhost).Host(cache)
        except Exception as e:
            self.error = f"WebAssembly host: {e}"
            return
        self.packages = self._packages()
        self._assign()
        self._start()

    # --- modules ------------------------------------------------------------------------------------------

    def _packages(self) -> list:
        """Every module file, uploaded ones first (a newer upload replaces a built-in one of the same name)."""
        found, seen = [], set()
        for folder in (os.path.join(self.data_dir, "modules") if self.data_dir else None,
                       os.path.join(self.builtin_dir, "modules") if self.builtin_dir else None):
            if not folder:
                continue
            for path in sorted(glob.glob(os.path.join(folder, "*.ecsm"))):
                try:
                    pkg = wasmhost.Package(path)
                except wasmhost.ModuleError as e:
                    self.log(str(e))
                    continue
                if pkg.name not in seen:
                    seen.add(pkg.name)
                    found.append(pkg)
        return found

    def _device_config(self) -> dict:
        if not self.data_dir:
            return {}
        try:
            with open(os.path.join(self.data_dir, "devices.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _data_file(self, name: str, spec: dict):
        """A device's data file for one module data entry: the uploaded one, else the built-in one."""
        key, types = spec["key"], spec.get("types") or [""]
        for base in (self.data_dir, self.builtin_dir):
            if not base:
                continue
            for ext in types:
                p = os.path.join(base, "devices", name, key + ext)
                if os.path.exists(p):
                    return p
        return None

    def _assign(self):
        cfg = self._device_config()
        for run in self.runs:
            d = run.device
            if run.status == "real":
                continue
            want = (cfg.get(d.name) or {}).get("module")
            if want == "":
                continue                                  # "no module" chosen on the page
            pkg = None
            if want:
                pkg = next((p for p in self.packages if p.name == want), None)
                if pkg is None:
                    run.error = f"module {want!r} is not installed"
                    continue
            else:
                scored = sorted(((p.match_score(d.identity, d.protocols, {e.index for x in d.pdos for e in x.entries}), p) for p in self.packages),
                                key=lambda x: -x[0])
                if scored and scored[0][0] > 0:
                    pkg = scored[0][1]
            if pkg is None:
                continue
            run.pkg = pkg
            run.settings = dict(pkg.settings_defaults(), **((cfg.get(d.name) or {}).get("settings") or {}))
            for spec in pkg.manifest.get("data") or []:
                p = self._data_file(d.name, spec)
                if p:
                    run.data_files[spec["key"]] = p
            run.status = "not started"

    # --- start (before OP) ----------------------------------------------------------------------------------

    def _slice(self, d, direction):
        pd = d.pd_out if direction == "out" else d.pd_in
        if not pd or not pd[1]:
            return 0, 0, 0
        start_bit, bits = pd
        return start_bit // 8, (start_bit % 8 + bits + 7) // 8, start_bit - start_bit % 8

    def _coe_pdo(self, d) -> list:
        """The objects in the device's process data: [index, subindex, bits, 0 outputs / 1 inputs, bit offset in the slice]."""
        out = []
        for side, (direction, pd) in enumerate((("Rx", d.pd_out), ("Tx", d.pd_in))):
            at = pd[0] % 8 if pd else 0
            for e in [e for p in d.pdos if p.direction == direction for e in p.entries]:
                if e.index and pd:
                    out.append([e.index, e.sub, e.bitlen, side, at])
                at += e.bitlen
        return out

    def init_config(self, run) -> dict:
        d = run.device
        out_off, out_len, out_bit0 = self._slice(d, "out")
        in_off, in_len, in_bit0 = self._slice(d, "in")

        def rel(direction, bit0):
            return [{"name": v.name, "bitoffset": v.bitoffs - bit0, "bitsize": v.bitsize, "type": v.type}
                    for v in self.bus.device_vars(d, direction)]
        data, extra = {}, {}
        for key, path in run.data_files.items():
            with open(path, "rb") as f:
                raw = f.read()
            if run.data_spec(key).get("kind") == "coe":
                try:
                    if "CoE" not in d.protocols:
                        raise coe.CoeError("the ENI gives this device no CoE")
                    raw = json.dumps(coe.compact(coe.load(raw, d.identity)), separators=(",", ":")).encode()
                except coe.CoeError as e:              # the device works without it (it has no CoE then)
                    run.data_errors[key] = str(e)
                    self.log(f"{d.name}: {os.path.basename(path)} not used: {e}")
                    continue
                extra = {"coe_startup": [[t, i, s, c, b.hex()] for t, i, s, c, b in coe.startup(d.coe_init)], "coe_pdo": self._coe_pdo(d)}
            data[key] = base64.b64encode(raw).decode()
        return {**extra, "name": d.name, "position": d.position, "address": d.phys_addr, "identity": d.identity,
                "protocols": d.protocols, "outputs": rel("out", out_bit0), "inputs": rel("in", in_bit0),
                "settings": run.settings, "data": data, "cycle_us": self.bus.cycle_us,
                "ip": devnet.device_ip(d.position) if run.pkg.ports else ""}

    def _start(self):
        loop_devices = []
        for run in self.runs:
            if not run.pkg:
                continue
            missing = [s.get("title") or s["key"] for s in run.pkg.manifest.get("data") or [] if s.get("required") and s["key"] not in run.data_files]
            if missing:
                run.status, run.error = "failed", f"file missing, upload it for this device: {', '.join(missing)}"
                continue
            d = run.device

            def module_log(level, text, run=run):
                run.log.append(text)
                del run.log[:-200]
                self.log(f"{run.device.name}: {text}")
            try:
                run.inst = (rtbundle if rtbundle.rt else wasmhost).Instance(self.host, run.pkg, module_log)
                out_off, out_len, _ = self._slice(d, "out")
                in_off, in_len, _ = self._slice(d, "in")
                current = bytes(self.images.get("input", b""))[in_off:in_off + in_len]
                run.inst.init(self.init_config(run), out_len, in_len, current)
                for a, b in ((1, 2), (2, 4), (4, 8)) if self.only is None else ():
                    run.inst.transition(a, b)
                run.inst.terminals()
                run.status, run.error = "running", ""
                loop_devices.append((run, out_off, in_off))
            except wasmhost.ModuleError as e:
                run.status, run.error, run.inst = "failed", str(e), None
        if loop_devices:
            self.areas, offs = machine.areas([(run.device.name, run.inst.terms) for run, _, _ in loop_devices])
            for k, a in self.areas.items():
                self.images[k] = bytearray(a["size"])
            self.loop = (rtbundle.Loop if rtbundle.rt else wasmhost.CycleLoop)(
                self.host, [(run.inst, o, i, f, t) for (run, o, i), f, t in zip(loop_devices, offs["from"], offs["to"])],
                self.images["output"], self.images["input"], self.bus.cycle_us,
                self.images.get("from_devices"), self.images.get("to_devices"))
            self.pull = {run.device.position: (run.inst, f) for (run, _, _), f in zip(loop_devices, offs["from"])
                         if run.inst.terms.get("from")}

    def listen(self, lock, address=devnet.device_ip):
        """Open the TCP ports of the running devices; lock = the simulator's, held around every module call."""
        for run in self.runs:
            if run.status == "running" and not run.net:
                run.net = [devnet.Port(run, address(run.device.position), p, lock, self.log) for p in run.pkg.ports]

    # --- running --------------------------------------------------------------------------------------------

    def run_at(self, pos: int):
        return self.runs[pos] if 0 <= pos < len(self.runs) else None

    def simulated(self, pos: int) -> bool:
        r = self.run_at(pos)
        return bool(r and r.pkg)

    def cycle(self):
        if not self.loop:
            return
        for inst, reason in self.loop.cycle():
            run = next(r for r in self.runs if r.inst is inst)
            run.status, run.error = "failed", reason
            self.log(f"{run.device.name}: stopped: {reason}")

    def transition(self, pos: int, to: int):
        """One device goes to another EtherCAT state, one step at a time. In Init it has no mailbox, so no network
        (EoE) either: its connections are dropped."""
        run = self.runs[pos]
        frm, run.al = run.al, to
        if run.status == "running":
            try:
                for a, b in steps(frm, to):
                    run.inst.transition(a, b)
                if pos in self.pull:           # no cycles below SafeOp: the machine must see the outputs go off
                    inst, off = self.pull[pos]
                    t = inst.terms["from"]
                    self.images["from_devices"][off:off + t["len"]] = inst.mem.read(inst.store, t["ptr"], t["ptr"] + t["len"])
            except wasmhost.ModuleError as e:
                run.status, run.error = "failed", str(e)
                self.log(f"{run.device.name}: {e}")
        if to == 1:
            for p in run.net:
                p.drop()

    def mailbox(self, pos: int, protocol: str, op: str, request: dict, node: str = ""):
        """The module's answer, or None when no running module handles this protocol for the device."""
        r = self.run_at(pos)
        if not r or not r.pkg or protocol not in (r.pkg.manifest.get("mailbox") or []):
            return None
        coe_key = next((s["key"] for s in r.pkg.manifest.get("data") or [] if s.get("kind") == "coe"), None) if protocol == "CoE" else None
        if coe_key and (coe_key not in r.data_files or coe_key in r.data_errors):
            return None                                       # no object dictionary for this device
        if r.status != "running":
            return {"error": f"Ecat: device not running ({r.error or r.status})"}
        try:
            return r.inst.mailbox({"protocol": protocol, "op": op, "node": node, "request": request})
        except wasmhost.ModuleError as e:
            return {"error": f"Ecat: module error ({e})"}

    def state(self) -> dict:
        out = {"host": self.error or (f"wasmtime {self.host.version}, loop {self.loop.mode}" if self.host and self.loop
                                       else f"wasmtime {self.host.version}" if self.host else ""),
               "modules": [{"name": p.name, "version": p.version, "title": p.manifest.get("title", ""),
                            "file": os.path.basename(p.path), "builtin": self._builtin(p),
                            "matches": p.manifest.get("matches") or [], "settings": p.manifest.get("settings") or [],
                            "data": p.manifest.get("data") or []} for p in self.packages],
               "devices": [r.info() for r in self.runs]}
        return out

    def _builtin(self, pkg) -> bool:
        return bool(self.builtin_dir) and os.path.abspath(pkg.path).startswith(os.path.abspath(self.builtin_dir) + os.sep)

    def device_state(self, pos: int):
        r = self.run_at(pos)
        if not r or not r.inst or r.status != "running":
            return None
        try:
            return r.inst.state()
        except wasmhost.ModuleError as e:
            return {"error": str(e)}

    def close(self):
        for run in self.runs:
            for p in run.net:
                p.close()
        if self.loop:
            self.loop.close()
            self.loop = None
