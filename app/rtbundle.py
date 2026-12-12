# SPDX-License-Identifier: MIT

"""Trial: the device modules and the bus cycle in the realtime bundle (native/bundle/rt.cpp) instead of this process.

  Rt         the requests to the bundle (one Data Layer node, bytes in and out)
  Host       compiles the modules here (the bundle has no compiler) and hands them over
  Instance   app/wasmhost.py's Instance with the module in the bundle
  Loop       the device table; sync() exchanges the process images with the simulator's
  Nodes      app/dlnodes.py without the realtime areas: the bundle owns them
"""

import ctypes
import json
import struct
import threading
import time

from app import dlnodes, fbs, shm, wasmhost
from app.wasmhost import CALL_FUEL, EXPORTS, NET_EXPORTS, ModuleError

NODE = "ecat-sim-rt/call"
AREAS = ("input", "output", "from_devices", "to_devices")
rt = None                         # the connected Rt (set by connect())


def connect(system):
    global rt
    rt = Rt(system)
    return rt


def blob(b: bytes) -> bytes:
    return struct.pack("<I", len(b)) + b


class Rt:

    def __init__(self, system):
        from ctrlxdatalayer.variant import Result, Variant
        self.Result, self.Variant = Result, Variant
        self.client = system.factory().create_client("ipc://")
        end = time.monotonic() + 20
        while not self.client.is_connected() and time.monotonic() < end:
            time.sleep(0.05)
        self.lock = threading.Lock()
        while True:                              # the bundle may start after the app
            try:
                self.stats()
                break
            except ModuleError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.2)

    def call(self, op: int, data: bytes = b"") -> bytes:
        from ctrlxdatalayer.clib import libcomm_datalayer as lib
        req = bytes([op]) + data
        with self.lock, self.Variant() as v:     # the answer comes back in v; not through Python lists (a module is 1 MB)
            lib.DLR_variantSetARRAY_OF_UINT8(v.get_handle(), (ctypes.c_uint8 * len(req)).from_buffer_copy(req), len(req))
            r, _ = self.client.write_sync(NODE, v)
            if r != self.Result.OK:
                raise ModuleError(f"realtime bundle: {r.name}")
            b = ctypes.string_at(lib.DLR_variantGetArrayOfUINT8(v.get_handle()), lib.DLR_variantGetCount(v.get_handle()))
        if not b or not b[0]:
            raise ModuleError(b[1:].decode(errors="replace") or "realtime bundle: no answer")
        return b[1:]

    def close(self):
        self.client.close()                      # before the Data Layer system stops

    def stats(self, again=False) -> dict:
        return json.loads(self.call(11, bytes([again]))[4:])


class Host(wasmhost.Host):

    def __init__(self, cache_dir):
        wasmtime, self.ffi, self.enter_wasm = wasmhost._wasmtime()
        self.wt = wasmtime
        cfg = wasmtime.Config()
        cfg.consume_fuel = True
        cfg.cranelift_opt_level = "speed"
        dll = self.ffi.dll                        # the bundle's settings (rt.cpp, start())
        for name, kind, value in (("gc_support", ctypes.c_bool, False), ("concurrency_support", ctypes.c_bool, False), ("wasm_threads", ctypes.c_bool, False),
                                  ("wasm_exceptions", ctypes.c_bool, False), ("wasm_component_model", ctypes.c_bool, False),
                                  ("signals_based_traps", ctypes.c_bool, False), ("memory_init_cow", ctypes.c_bool, False),
                                  ("memory_reservation", ctypes.c_uint64, wasmhost.MEMORY_LIMIT), ("memory_guard_size", ctypes.c_uint64, 0),
                                  ("memory_reservation_for_growth", ctypes.c_uint64, 0), ("max_wasm_stack", ctypes.c_size_t, 64 * 1024)):
            f = getattr(dll, f"wasmtime_config_{name}_set")
            f.argtypes, f.restype = [ctypes.c_void_p, kind], None
            f(ctypes.cast(cfg.ptr(), ctypes.c_void_p), value)
        self.engine = wasmtime.Engine(cfg)
        import os
        self.cache_dir = cache_dir + "-rt"
        os.makedirs(self.cache_dir, exist_ok=True)
        self.compiled, self.ids = {}, {}
        from importlib.metadata import version
        self.version = version("wasmtime")
        rt.call(1)                                # nothing left of an earlier run

    def module(self, pkg) -> int:
        if pkg.sha not in self.ids:
            self.ids[pkg.sha], = struct.unpack("<I", rt.call(2, blob(bytes(self.compile(pkg).serialize()))))
        return self.ids[pkg.sha]


class Mem:
    def __init__(self, inst):
        self.inst = inst

    def read(self, store, a, b):
        return rt.call(5, struct.pack("<III", self.inst.id, a, b - a))[4:]

    def write(self, store, data, p):
        rt.call(6, struct.pack("<II", self.inst.id, p) + blob(bytes(data)))

    def data_len(self, store):
        return wasmhost.MEMORY_LIMIT             # the bundle checks every access itself


class Instance(wasmhost.Instance):

    def __init__(self, host, pkg, log):
        self.host, self.pkg, self.log, self.store = host, pkg, log, self
        self.id, = struct.unpack("<I", rt.call(3, struct.pack("<I", host.module(pkg))))
        names = {e.name for e in host.compile(pkg).exports}
        self.f = {k: k for k in EXPORTS[1:] + ("free", "terminals") + NET_EXPORTS if k in names}
        self.mem = Mem(self)
        self.out_ptr = self.in_ptr = self.out_len = self.in_len = 0
        self.terms, self.failed, self.errors, self.fuel_left = {}, "", 0, 0

    def get_fuel(self):
        return self.fuel_left

    def _request(self, name, args=(), data=b"", flags=0, fuel=CALL_FUEL):
        try:
            b = rt.call(4, struct.pack("<IQ", self.id, fuel) + blob(name.encode()) + bytes([len(args)]) +
                        b"".join(struct.pack("<I", a & 0xFFFFFFFF) for a in args) + bytes([flags]) + blob(data))
        except ModuleError as e:
            self.errors += 1
            raise ModuleError(f"{self.pkg.name} {name}: {str(e).splitlines()[0]}") from e
        finally:
            self.drain()
        v, self.fuel_left = struct.unpack("<qQ", b[:16])
        return v, b[20:]

    def drain(self):
        b = rt.call(12, struct.pack("<I", self.id))
        n, p = struct.unpack("<I", b[:4])[0], 4
        for _ in range(n):
            level, size = struct.unpack("<iI", b[p:p + 8])
            self.log(level, b[p + 8:p + 8 + size].decode("utf-8", "replace"))
            p += 8 + size

    def call(self, name, *args, fuel=CALL_FUEL):
        return self._request(name, args, fuel=fuel)[0]

    def _packed(self, value):
        value &= 0xFFFFFFFFFFFFFFFF
        return bytes(self.mem.read(None, value >> 32, (value >> 32) + (value & 0xFFFFFFFF)))

    def mailbox(self, req):                      # one request each instead of five
        return json.loads(self._request("mailbox", data=json.dumps(req).encode(), flags=7)[1])

    def net_data(self, conn, data):
        return self._request("net_data", (conn,), data, 7)[1]

    def settings(self, changes):
        r = self._request("settings", data=json.dumps(changes).encode(), flags=5)[0]
        if r != 0:
            raise ModuleError(f"{self.pkg.name}: settings refused ({r}); see the module's log")

    def state(self):
        return json.loads(self._request("state", flags=2)[1] or b"null")


class Loop:
    """The bundle's device table. The areas must exist first, so it is handed over by Nodes.start()."""
    mode = "realtime bundle"

    def __init__(self, host, devices, out_image, in_image, cycle_us, from_image=None, to_image=None):
        self.devices, self.cycle_us = devices, cycle_us

    def install(self):
        b = b""
        for inst, out_off, in_off, from_off, to_off in self.devices:
            f, t = (inst.terms.get(k) or {"ptr": 0, "len": 0} for k in ("from", "to"))
            b += struct.pack("<IQ12I", inst.id, inst.pkg.cycle_fuel, inst.out_ptr, inst.out_len, inst.in_ptr, inst.in_len, out_off, in_off,
                             f["ptr"], f["len"], from_off, t["ptr"], t["len"], to_off)
        rt.call(8, struct.pack("<II", len(self.devices), self.cycle_us) + b)

    def cycle(self):                             # the bundle's task does it
        return []

    def close(self):
        rt.call(10, struct.pack("<I", 0))


def patches(old: bytes, new: bytes) -> list:
    """[(offset, bytes)] where new differs from old."""
    out, i, n = [], 0, min(len(old), len(new))
    while i < n:
        if old[i] != new[i]:
            j = i
            while j < n and old[j] != new[j]:
                j += 1
            out.append((i, bytes(new[i:j])))
            i = j
        else:
            i += 1
    return out


class Nodes(dlnodes.DlNodes):
    SYNC = 0.05
    _task_ms = None
    bus = None                                   # the app's Data Layer client (core.serve)

    def _areas(self):
        for k, a in self.sim.areas.items():
            m = a.get("map_fbs") or fbs.memory_map(a["map_json"])
            rt.call(7, bytes([AREAS.index(k)]) + blob(a["base"].encode()) + struct.pack("<II", a["size"], a["revision"]) +
                    blob(bytes(m)) + blob(self.sim.image(k)))
            self.status["areas"][k] = f"{a['size']} bytes, {len(a['vars'])} variables (realtime bundle)"
            self.areas[k] = a

    def start(self):
        areas, self.sim.areas = self.sim.areas, {}
        try:
            super().start()                      # types and nodes; no areas, no thread
        finally:
            self.sim.areas = areas
        self._areas()
        if self.sim.devices.loop:
            self.sim.devices.loop.install()
        else:
            self.log("No device runs: " + self.sim.devices.error + " " + "; ".join(f"{r.device.name}: {r.error}" for r in self.sim.devices.runs))
        self._thread = threading.Thread(target=self._sync, name="sync", daemon=True)
        self._thread.start()
        self._schedule()

    def _schedule(self):
        """Into the scheduler once; a new cycle time is a setting of the task then (registering again during a state
        switch of the scheduler fails the switch)."""
        us = round(self.cycle_ms * 1000)
        p = "scheduler/tasks/ecatsim/properties"
        if self._task_ms is None:
            rt.call(10, struct.pack("<I", us))
        else:
            v = self.bus.read(p)
            if v["cycletime"] != us:
                self.bus.write(p, {**v, "cycletime": us})
        self._task_ms = self.cycle_ms

    def stop(self):
        self._stop.set()
        self._thread.join(2)
        rt.call(10, struct.pack("<I", 0))
        self.areas.clear()
        rt.call(1)
        super().stop()

    def _sync(self):
        """The page's and the nodes' view: what changed here goes to the bundle, then its images come back."""
        from app.sim import ESM
        last = {k: self.sim.image(k) for k in self.areas}
        while not self._stop.wait(self.SYNC):
            try:
                with self.sim.lock:
                    run = ESM.get(self.sim.state["currentState"], 8) >= ESM["safeop"]
                    p = [(k, o, b) for k in last for o, b in patches(last[k], self.sim.images[k])]
                    b = rt.call(9, struct.pack("<BI", run, len(p)) + b"".join(struct.pack("<BI", AREAS.index(k), o) + blob(d) for k, o, d in p))
                    at = 0
                    for k in AREAS:
                        n, = struct.unpack("<I", b[at:at + 4])
                        if k in last:
                            last[k] = b[at + 4:at + 4 + n]
                            self.sim.images[k][:] = last[k]
                        at += 4 + n
                    n, = struct.unpack("<I", b[at:at + 4])
                    st = struct.unpack(f"<{'iI' * n}", b[at + 4:at + 4 + 8 * n])[::2]
                for (inst, *_), s in zip(self.sim.devices.loop.devices if self.sim.devices.loop else [], st):
                    if s and not inst.failed:
                        inst.failed = "cycle: trap (step budget, memory or a fault in the module)" if s == 1 else "cycle: wasmtime error"
                        r = next(r for r in self.sim.devices.runs if r.inst is inst)
                        r.status, r.error = "failed", inst.failed
                        self.log(f"{r.device.name}: stopped: {inst.failed}")
                if self.cycle_ms != self._task_ms:
                    self._schedule()
                self.status["cycles"] = rt.stats()["cycles"]
                self.status["rt_error"], self.status["trigger"] = "", "scheduler"
            except Exception as e:
                if self.status["rt_error"] != str(e):
                    self.log(f"realtime bundle: {e}")
                self.status["rt_error"] = str(e)
