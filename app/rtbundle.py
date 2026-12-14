# SPDX-License-Identifier: MIT

"""The device modules and the bus cycle in the realtime bundle (native/bundle/rt.cpp) instead of this process: the
ctrlX scheduler runs them in the task "ecatsim", right after MOTION's. Without the bundle (development, or it isn't
loaded yet) app/wasmhost.py and app/dlnodes.py do the same on an own timer.

  Rt         the requests to the bundle (one Data Layer node, bytes in and out)
  Host       compiles the modules here (the bundle has no compiler) and hands them over
  Instance   app/wasmhost.py's Instance with the module in the bundle
  Loop       the device table; sync() exchanges the process images with the simulator's
  Nodes      app/dlnodes.py without the realtime areas: the bundle owns them
  Hybrid     the same for hybrid mode: the devices on a network port instead of the master's nodes
"""

import ctypes
import json
import os
import struct
import threading
import time
from importlib.metadata import version

from app import dlnodes, fbs, line, machine, wasmhost
from app.wasmhost import CALL_FUEL, EXPORTS, NET_EXPORTS, ModuleError

NODE = "ecat-sim-rt/call"
AREAS = ("input", "output", "from_devices", "to_devices")
TASK = "ecatsim"                             # its task (rt.cpp)
PROPERTIES = f"scheduler/tasks/{TASK}/properties"
WATCHDOG = f"scheduler/tasks/{TASK}/watchdog"
ERRORS = WATCHDOG + "/cyclic/error-count"
STEPS = ("between two cycles", "at the start", "receiving frame {}", "answering frame {}", "sending frame {}", "watching the line",
         "reading the shared areas", "in the module of device {}", "writing the shared areas", "at the end")     # rt.cpp, Trace::Step
rt = None                                    # the connected Rt (connect()); None: no bundle
error = "not on a ctrlX"                     # why not
_candidate = None


def where(step: int, index: int) -> str:
    return STEPS[step].format(index + 1) if step < len(STEPS) else f"step {step}"


def connect(system, wait: float = 0) -> bool:
    """Look for the bundle, up to wait seconds (it may start after the app)."""
    global rt, error, _candidate
    _candidate = _candidate or Rt(system)
    end = time.monotonic() + wait
    while not rt:
        try:
            _candidate.session = _candidate.stats()["session"]
            rt, error = _candidate, ""
        except ModuleError as e:
            error = f"the realtime bundle doesn't answer ({e})"
            if time.monotonic() >= end:
                return False
            time.sleep(0.2)
    return True


def close():
    """When the app stops: the callable out of the scheduler, the client closed (before the Data Layer system stops)."""
    global rt, _candidate
    if rt:
        try:
            rt.call(1)
            rt.call(10, struct.pack("<I", 0))
            end = time.monotonic() + 5
            while rt.stats()["sched"] == "busy" and time.monotonic() < end:
                time.sleep(0.05)
        except ModuleError:
            pass
    if _candidate:
        _candidate.client.close()
    rt = _candidate = None


def blob(b: bytes) -> bytes:
    return struct.pack("<I", len(b)) + b


class Rt:

    def __init__(self, system):
        from ctrlxdatalayer.variant import Result, Variant
        self.Result, self.Variant = Result, Variant
        self.client = system.factory().create_client("ipc://")
        self.lock = threading.Lock()
        self.session = None                      # of the bundle's run the bus was built in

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

    def stats(self, again=False) -> dict:
        return json.loads(self.call(11, bytes([again]))[4:])

    def trace(self) -> dict:
        return json.loads(self.call(18)[4:])


    def release_boot(self) -> str:
        """ctrlX may go on starting (rt.cpp, hold_boot)."""
        return self.call(19)[4:].decode()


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
        self.cache_dir = cache_dir + "-rt"
        os.makedirs(self.cache_dir, exist_ok=True)
        self.compiled, self.ids = {}, {}
        self.version = version("wasmtime")
        rt.call(1)                                # nothing left of an earlier run
        rt.session = rt.stats()["session"]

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
        pass                                     # Nodes.stop() did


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
    """Everything is prepared first (areas, modules, device table); the callable is offered to the scheduler last and
    stays there while the app runs: registering during a state switch of the scheduler makes the switch fail."""
    SYNC = 0.05
    WATCHDOG_LIMIT = 1000                    # missed time slots in a row before the scheduler stops the task

    def __init__(self, *args, bus=None, **kw):
        super().__init__(*args, **kw)
        self.bus = bus                           # the app's Data Layer client
        self.lost = False                        # the automation core was restarted: core builds the bus again
        self._armed_us = 0                       # the task's cycle time it was armed with; 0: not armed
        self._offered = 0.0
        self._cycles, self._late = -1, 0
        self._next_try = 0.0
        self.status.update(trigger="stopped", trigger_error="", watchdog="", avg_us=0, max_us=0, halted="", last_halt="")

    def _create_areas(self):
        for k, a in self.sim.areas.items():
            self._create_area(k, a)
            self.areas[k] = a

    def _create_area(self, k, a):
        m = a.get("map_fbs") or fbs.memory_map(a["map_json"])
        rt.call(7, bytes([AREAS.index(k)]) + blob(a["base"].encode()) + struct.pack("<II", a["size"], a["revision"]) +
                blob(bytes(m)) + blob(self.sim.image(k)))
        self.status["areas"][k] = f"{a['size']} bytes, {len(a['vars'])} variables"

    def _run(self):                              # the areas exist now
        if self.sim.devices and self.sim.devices.loop:
            self.sim.devices.loop.install()
        if self.sim.drives:
            self.log(f"Devices without a module are only updated every {self.SYNC * 1000:g} ms")
        self._thread = threading.Thread(target=self._sync, name="sync", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(5)
        self.areas.clear()
        try:
            rt.call(1)                           # the callable stays, with nothing to do
        except ModuleError as e:
            self.log(str(e))
        super().stop()

    # --- the task -------------------------------------------------------------------------------------------------

    def task_us(self) -> int:
        return round(self.cycle_ms * 1000)

    def arm(self):
        """The devices run again after cycles that were too long ("tripped"); from core, when the cycle time is set."""
        if self._armed_us:
            rt.call(13, struct.pack("<I", self._armed_us))

    def _schedule(self, st: dict):
        """Offer the callable once. It does nothing until the task's watchdog is set and read back here; then it is armed.
        Called every second."""
        us, state = self.task_us(), st["sched"]
        if state == "busy" or time.monotonic() < self._next_try:
            return
        if state != "ok":
            self._armed_us, self._offered = 0, time.monotonic()
            self._next_try = time.monotonic() + (0 if state == "off" else 10)
            if state != "off":
                self._problem(f"the scheduler refused the callable ({state})")
            rt.call(10, struct.pack("<I", us))
            return
        if self._armed_us == us:
            return
        self._next_try = time.monotonic() + 5
        try:
            p = self.bus.read(PROPERTIES)
        except Exception as e:                   # the scheduler makes the task a moment after it got the callable
            self._next_try = 0.0
            if time.monotonic() - self._offered > 8:
                self._problem(f"the task {TASK} is not there: {e}")
            return
        problem = ""
        try:
            self._next_try = 0.0
            if p["cycletime"] != us:
                # only in SERVICE: changed while it runs, the task misses its time slot, the scheduler's watchdog stops it, and it
                # stays stopped (X3, 2026-12-13)
                if self.bus.read("scheduler/admin/state")["state"] == "SERVICE":
                    self.bus.write(PROPERTIES, {**p, "cycletime": us})
                    p = self.bus.read(PROPERTIES)
                if p["cycletime"] != us:
                    problem = f"the task {TASK} runs every {p['cycletime']} µs instead of {us}: it can only be changed while ctrlX is in SERVICE"
        except Exception as e:
            self._next_try = time.monotonic() + 5
            problem = f"cycle time of the task {TASK}: {e}"
        if self._armed_us != p["cycletime"]:
            if not self._set_watchdog():
                self._next_try = time.monotonic() + 2
                self._problem("not started: the watchdog of the task " + TASK + " can't be set")
                return
            self._armed_us = p["cycletime"]
            self.arm()
            self.log(f"Scheduler task {TASK}: {self._armed_us} µs, watchdog on")
        self._problem(problem)

    def _problem(self, text):
        if text and text != self.status["trigger_error"]:
            self.log("Realtime task: " + text)
        self.status["trigger_error"] = text

    def _set_watchdog(self) -> bool:
        """It counts the missed time slots. The scheduler stops a task after max-consecutive-errors, and that is a
        system error (F6, all axes stop) whatever the class says, so that limit is only for a task that hangs;
        cycles that take too long stop the devices in the bundle itself ("tripped"). CONTINUE: with DISABLE one late cycle
        stopped the task for good, and in hybrid mode the whole line with it (X3, 2026-12-13). True: it is as set here."""
        reaction = WATCHDOG + "/cyclic/error-reaction/"
        want = {"max-consecutive-errors": self.WATCHDOG_LIMIT, "error-class": {"type": "F0"}, "configuration": {"type": "CONTINUE"}}
        try:
            if self.bus.read(WATCHDOG)["type"] != "CYCLE":
                self.bus.create(WATCHDOG, {"type": "CYCLE"})
            for k, v in want.items():
                self.bus.write(reaction + k, v)
            kind, found = self.bus.read(WATCHDOG)["type"], {k: self.bus.read(reaction + k) for k in want}
            ok = kind == "CYCLE" and found == want
            self.status["watchdog"] = "on" if ok else f"not set: {kind}, {found}"
            return ok
        except Exception as e:
            self.status["watchdog"] = f"not set: {e}"
            return False

    # --- the page's and the nodes' view -----------------------------------------------------------------------------

    def _sync(self):
        """What changed here goes to the bundle, then its images come back."""
        self._last = {k: self.sim.image(k) for k in self.areas}
        due = 0.0
        while not self._stop.is_set():
            try:
                self._exchange()
                if time.monotonic() >= due:
                    due = time.monotonic() + 1
                    self._check(rt.stats())
                self.status["rt_error"] = ""
            except Exception as e:
                if self.status["rt_error"] != str(e):
                    self.log(f"realtime bundle: {e}")
                self.status["rt_error"] = str(e)
                self.status["trigger"] = "stopped"
                try:
                    self.lost = self.lost or rt.stats()["session"] != rt.session
                except Exception:
                    pass
                self._hangs()
                self._stop.wait(0.5)
            self._stop.wait(self.SYNC)

    def _check(self, st: dict):
        if st["session"] != rt.session:
            self.lost = True
            raise ModuleError("the automation core was restarted")
        self._schedule(st)
        running = st["cycles"] != self._cycles
        known, self._cycles = self._cycles >= 0, st["cycles"]
        if known:                                # the first look can't say whether it runs
            self._halted(running)
        if st["tripped"] and not self.status.get("tripped"):
            self.log(f"The devices were stopped: their cycle took longer than {self.cycle_ms:g} ms several times in a row")
        self.status.update(cycles=st["cycles"], trigger="scheduler" if running else "stopped", tripped=st["tripped"],
                           avg_us=round(st["avg_us"], 1), max_us=st["max_us"], missed=st["busy"], device_skips=st["device_skips"])

    def _halted(self, running: bool):
        """The scheduler's watchdog stopped the task because a cycle didn't come back: it stays stopped until its error is reset
        in SERVICE. In hybrid mode all devices of the line are lost then, the real ones too: it looks like a broken cable."""
        n = 0
        try:
            late = self.bus.read(ERRORS)         # all late cycles since the last reset; the scheduler's limit is for those in a row
            if running or late < self._late:
                self._late = late
            elif late - self._late >= self.WATCHDOG_LIMIT:
                n = late - self._late            # else it stands because of SERVICE or starts just now
        except Exception:                        # no watchdog yet
            pass
        if not n:
            self.status["halted"] = ""
        elif not self.status.get("halted"):
            try:
                t = rt.trace()
                at = f"the cycle was {where(t['step'], t['index'])} (cycle {t['tick']})"
            except Exception as e:
                at = f"where it was is not known ({e})"
            self._halt(f"the scheduler's watchdog stopped the task {TASK} after {n} missed cycles; {at}")

    def _hangs(self):
        """The bundle refuses requests because a cycle holds the bus, and no watchdog has ended it."""
        try:
            t = rt.trace()
        except Exception:
            return
        if t["step"] and t["age_us"] > 1000000 and not self.status.get("halted"):
            self._halt(f"a cycle of the task {TASK} doesn't come back; it is {where(t['step'], t['index'])} (cycle {t['tick']})")

    def _halt(self, text: str):
        self.status["halted"] = text
        self.status["last_halt"] = time.strftime("%Y-%m-%d %H:%M:%S ") + text
        self.log("Realtime task: " + text)

    def _exchange(self):
        from app.sim import ESM
        last, sim = self._last, self.sim
        with sim.lock:
            run = ESM.get(sim.state["currentState"], 8) >= ESM["safeop"]
            if run:
                sim.cycle_drives()
            p = [(k, o, b) for k in last for o, b in patches(last[k], sim.images[k])]
            b = rt.call(9, struct.pack("<BI", run, len(p)) + b"".join(struct.pack("<BI", AREAS.index(k), o) + blob(d) for k, o, d in p))
            at, out = 0, None
            for k in AREAS:
                n, = struct.unpack("<I", b[at:at + 4])
                if k in last:
                    new = b[at + 4:at + 4 + n]
                    if n != len(last[k]):
                        raise ModuleError("the bundle has another bus")
                    if k == "output" and new != last[k]:
                        out = (last[k], new)
                    last[k] = new
                    sim.images[k][:] = new
                at += 4 + n
            n, = struct.unpack("<I", b[at:at + 4])
            st = struct.unpack(f"<{'iI' * n}", b[at + 4:at + 4 + 8 * n])[::2]
        if out:
            self.log_outputs(*out)
        loop = sim.devices.loop if sim.devices else None
        for (inst, *_), s in zip(loop.devices if loop else [], st):
            if s and not inst.failed:
                inst.failed = "cycle: trap (step budget, memory or a fault in the module)" if s == 1 else "cycle: wasmtime error"
                r = next(r for r in sim.devices.runs if r.inst is inst)
                r.status, r.error = "failed", inst.failed
                self.log(f"{r.device.name}: stopped: {inst.failed}")


class Hybrid(Nodes):
    """The real master has the bus. The bundle answers its frames on a network port for the simulated devices (app/line.py); here
    only the machine side is on the Data Layer."""
    WATCHDOG_LIMIT = 100000 // line.TICK_US  # 100 ms

    def __init__(self, *args, port="", **kw):
        super().__init__(*args, **kw)
        self.port, self.line = port, None
        self.status.update(hybrid={"port": port, "open": False, "error": "", "frames": 0})

    def task_us(self):
        return line.TICK_US

    def _create_areas(self):
        for k in ("input", "output"):            # only images: the master's areas are its own
            image = self.sim.image(k)
            rt.call(7, bytes([AREAS.index(k)]) + blob(b"") + struct.pack("<II", len(image), 0) + blob(b"") + blob(image))
        machine_side = {k: a for k, a in self.sim.areas.items() if k not in ("input", "output")}
        for k, a in machine_side.items():
            self._create_area(k, a)
        self.areas = {k: self.sim.areas[k] for k in AREAS if k in self.sim.areas}

    def start(self):
        for path in self.sim.served_paths():
            if path.startswith(machine.BASE.split("/instances/")[0]):
                self._register(path)
        self._create_areas()
        self.log(f"Hybrid mode: {len(self.sim.hybrid)} simulated devices, {self.status['nodes']} nodes of the machine side")
        self._run()

    def _run(self):
        plan = line.Plan(self.sim.master.bus, self.sim.hybrid)
        loop = self.sim.devices.loop if self.sim.devices else None
        if loop:
            loop.install()
        names = [d.name for d in plan.devices]
        chips = [names.index(next(r for r in self.sim.devices.runs if r.inst is inst).device.name) for inst, *_ in loop.devices] if loop else []
        every = max(1, round(self.sim.master.bus.cycle_us / line.TICK_US))
        self._setup = blob(self.port.encode()) + struct.pack("<I", every) + plan.setup() + struct.pack(f"<I{len(chips)}I", len(chips), *chips)
        self.line = line.Line(self.sim, plan, lambda: rt.call(15), lambda b: rt.call(16, b), self.log)
        self._open()
        self.line.start()
        self._thread = threading.Thread(target=self._sync, name="sync", daemon=True)
        self._thread.start()

    def _open(self):
        self._retry = time.monotonic() + 5
        try:
            rt.call(14, self._setup)
            self.status["hybrid"] = {**self.status["hybrid"], "open": True, "error": ""}
            self.log(f"Hybrid mode: answering on {self.port}")
        except ModuleError as e:
            if self.status["hybrid"]["error"] != str(e):
                self.log(f"Hybrid mode: {e}")
            self.status["hybrid"] = {**self.status["hybrid"], "open": False, "error": str(e)}

    def stop(self):
        if self.line:
            self.line.stop()
        super().stop()

    def _check(self, st):
        super()._check(st)
        if self.status["hybrid"]["open"]:
            s = json.loads(rt.call(17, b"\0")[4:])
            self.status["hybrid"] = {**s, "port": self.port, "error": s["error"] or self.line.error, "al": dict(zip([d.name for d in self.line.plan.devices], self.line.state))}
        elif time.monotonic() > self._retry:
            self._open()


def port_off():
    """Hybrid mode is left: the bundle closes the port."""
    if rt:
        rt.call(14, blob(b"") + struct.pack("<I", 1))


def idle():
    """Mode off: nothing of the simulator runs in the bundle, and the scheduler doesn't call it. The scheduler keeps the empty
    task until the automation core starts again: deleting it is refused in SERVICE (DL_INVALID_OPERATION_MODE, bench 2026-12-13)."""
    if not rt:
        return
    port_off()
    rt.call(1)
    end = time.monotonic() + 5
    while rt.stats()["sched"] == "busy" and time.monotonic() < end:
        time.sleep(0.05)
    rt.call(10, struct.pack("<I", 0))
