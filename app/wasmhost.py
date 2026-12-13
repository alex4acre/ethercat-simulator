# SPDX-License-Identifier: MIT

"""The WebAssembly host for device modules (docs/design-0.2.md §3.6, §3.7, §4).

  Package   a .ecsm file (zip: module.json, module.wasm, data/...), checked when loaded
  Compiler  one wasmtime Engine; each module compiled once, kept precompiled (.cwasm) next to the packages, so the
            next start only loads it (1.3 ms instead of 1.2 s on the X3)
  Instance  one per device, in its own Store: own memory (32 MB limit), own fuel (step budget), imports log and
            now_us only - a module that needs anything else fails to load
  Loop      every device's cycle call in C (native/cycle.c -> app/_cycle.so): one call per bus cycle; Python
            fallback (FastCall) where the .so is missing

Everything is created before the bus goes to OP; nothing is compiled or instantiated in the cycle.
"""

import ctypes
import hashlib
import json
import os
import platform
import time
import zipfile

from app import devnet

MEMORY_LIMIT = 32 * 1024 * 1024
CALL_FUEL = 50_000_000          # mailbox / settings / state: generous (~50 ms)
INIT_FUEL = 2_000_000_000       # init (once, before OP): parses data files
CYCLE_FUEL_DEFAULT = 20_000     # per cycle call, unless module.json says cycle_steps (capped)
CYCLE_FUEL_MAX = 200_000        # 200 000 steps took 12.5 ms on the X3 (spike)
NATIVE_LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_cycle.so")
TERMINALS_MAX = 64 * 1024       # bytes per device and direction
NET_EXPORTS = ("net_open", "net_data", "net_close")     # needed with "tcp" in module.json (app/devnet.py)
EXPORTS = ("memory", "alloc", "abi_version", "init", "transition", "cycle", "mailbox", "settings", "state")


class ModuleError(Exception):
    pass


def _wasmtime():
    try:
        import wasmtime
        from wasmtime import _ffi as ffi
        from wasmtime._func import enter_wasm
        return wasmtime, ffi, enter_wasm
    except ImportError as e:
        raise ModuleError(f"wasmtime is not available: {e}") from e


def available() -> bool:
    try:
        _wasmtime()
        return True
    except ModuleError:
        return False


class Package:
    """A module file: manifest, code and default data."""

    def __init__(self, path: str):
        self.path = path
        try:
            with zipfile.ZipFile(path) as z:
                self.manifest = json.loads(z.read("module.json"))
                self.wasm = z.read("module.wasm")
                self.data = {n[len("data/"):]: z.read(n) for n in z.namelist() if n.startswith("data/") and not n.endswith("/")}
        except (OSError, KeyError, zipfile.BadZipFile, ValueError) as e:
            raise ModuleError(f"{os.path.basename(path)}: not a module file ({e})") from e
        m = self.manifest
        for key in ("name", "version", "abi"):
            if key not in m:
                raise ModuleError(f"{os.path.basename(path)}: module.json has no {key!r}")
        if m["abi"] != 1:
            raise ModuleError(f"{m['name']}: ABI {m['abi']}, this ecat-sim knows ABI 1")
        try:
            self.ports = devnet.ports(m)
        except ValueError as e:
            raise ModuleError(f"{m['name']}: {e}") from e
        self.name, self.version = m["name"], m["version"]
        self.sha = hashlib.sha256(self.wasm).hexdigest()

    @property
    def cycle_fuel(self) -> int:
        return min(int(self.manifest.get("cycle_steps") or CYCLE_FUEL_DEFAULT), CYCLE_FUEL_MAX)

    def settings_defaults(self) -> dict:
        return {s["key"]: s.get("default") for s in self.manifest.get("settings") or [] if "key" in s}

    def match_score(self, identity: dict, protocols: list, objects=()) -> int:
        """How well the module fits a device: 0 = not at all; more fields matched = higher. "objects": CoE objects that must be
        in its process data (above a vendor's general module, below one for exactly this product)."""
        best = 0
        for m in self.manifest.get("matches") or []:
            score = 1
            for key in ("vendorId", "productCode", "revisionNumber"):
                if key in m:
                    if identity.get(key) != m[key]:
                        score = 0
                        break
                    score += 2
            if score and m.get("protocols"):
                if not set(m["protocols"]) <= set(protocols):
                    score = 0
                else:
                    score += 1
            if score and m.get("objects"):
                score = score + 3 if {int(o, 16) for o in m["objects"]} <= set(objects) else 0
            best = max(best, score)
        return best


class Host:
    """The engine and the compiled modules (cache folder for .cwasm files)."""

    def __init__(self, cache_dir: str):
        wasmtime, self.ffi, self.enter_wasm = _wasmtime()
        self.wt = wasmtime
        cfg = wasmtime.Config()
        cfg.consume_fuel = True
        cfg.cranelift_opt_level = "speed"
        self.engine = wasmtime.Engine(cfg)
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.compiled = {}            # sha -> wasmtime.Module
        try:
            from importlib.metadata import version
            self.version = version("wasmtime")
        except Exception:
            self.version = "?"

    def compile(self, pkg: Package):
        """The compiled module: from memory, from the .cwasm cache, or compiled now (and cached)."""
        if pkg.sha in self.compiled:
            return self.compiled[pkg.sha]
        cwasm = os.path.join(self.cache_dir, f"{pkg.sha[:32]}-{self.version}-{platform.machine()}.cwasm")
        module = None
        if os.path.exists(cwasm):
            try:
                module = self.wt.Module.deserialize_file(self.engine, cwasm)
            except Exception:
                module = None                  # other wasmtime build: compile again
        if module is None:
            try:
                module = self.wt.Module(self.engine, pkg.wasm)
            except Exception as e:
                raise ModuleError(f"{pkg.name}: does not compile ({e})") from e
            try:
                tmp = cwasm + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(module.serialize())
                os.replace(tmp, cwasm)
            except OSError:
                pass
        names = {e.name for e in module.exports}
        missing = [n for n in EXPORTS + (NET_EXPORTS if pkg.ports else ()) if n not in names]
        if missing:
            raise ModuleError(f"{pkg.name}: exports missing: {', '.join(missing)}")
        bad = [f"{i.module}.{i.name}" for i in module.imports if (i.module, i.name) not in (("env", "log"), ("env", "now_us"))]
        if bad:
            raise ModuleError(f"{pkg.name}: needs imports this host does not give: {', '.join(bad)}")
        self.compiled[pkg.sha] = module
        return module


class FastCall:
    """A call into an i32-only export with the argument array prepared once (wasmtime-py's own call converts every
    value on each call: ~100+ us per call on the X3)."""

    def __init__(self, host, store, func, n_params):
        ffi = host.ffi
        self.host, self.store, self.func, self.n = host, store, func, n_params
        self.params = (ffi.wasmtime_val_t * max(n_params, 1))()
        for v in self.params:
            v.kind = ffi.WASMTIME_I32
        self.results = (ffi.wasmtime_val_t * 1)()

    def __call__(self, *args):
        ffi = self.host.ffi
        for i, a in enumerate(args):
            self.params[i].of.i32 = a
        with self.host.enter_wasm(self.store) as trap:
            err = ffi.wasmtime_func_call(self.store._context(), ctypes.byref(self.func._func), self.params, self.n,
                                         self.results, 1, trap)
            if err:
                raise self.host.wt.WasmtimeError._from_ptr(err)
        return self.results[0].of.i32


class Instance:
    """One device's module instance."""

    def __init__(self, host: Host, pkg: Package, log):
        self.host, self.pkg, self.log = host, pkg, log
        wt = host.wt
        self.store = wt.Store(host.engine)
        self.store.set_limits(memory_size=MEMORY_LIMIT)
        linker = wt.Linker(host.engine)

        def _log(caller, level, ptr, n):
            try:
                text = bytes(caller["memory"].read(caller, ptr, ptr + min(n, 4000))).decode("utf-8", "replace")
            except Exception:
                text = "(unreadable log text)"
            self.log(level, text)

        linker.define_func("env", "log", wt.FuncType([wt.ValType.i32()] * 3, []), _log, access_caller=True)
        linker.define_func("env", "now_us", wt.FuncType([], [wt.ValType.i64()]), lambda: time.monotonic_ns() // 1000)
        self.store.set_fuel(CALL_FUEL)
        try:
            self.inst = linker.instantiate(self.store, host.compile(pkg))
        except wt.WasmtimeError as e:
            raise ModuleError(f"{pkg.name}: cannot start ({e})") from e
        ex = self.inst.exports(self.store)
        self.mem = ex["memory"]
        self.f = {k: ex[k] for k in EXPORTS if k != "memory"}
        for name in ("free", "terminals") + NET_EXPORTS:
            if name in ex:
                self.f[name] = ex[name]          # optional
        self.out_ptr = self.in_ptr = 0
        self.out_len = self.in_len = 0
        self.terms = {}               # "from"/"to" -> {"ptr", "len", "vars"}: the machine side (terminals())
        self.failed = ""              # why the device stopped (set by the cycle loop)
        self.errors = 0               # acyclic calls that trapped

    def call(self, name, *args, fuel=CALL_FUEL):
        """An acyclic call; a trap (fuel, memory, fault) fails only this call (the cycle loop marks devices failed)."""
        self.store.set_fuel(fuel)
        try:
            return self.f[name](self.store, *args)
        except Exception as e:
            self.errors += 1
            raise ModuleError(f"{self.pkg.name} {name}: {str(e).splitlines()[0]}") from e

    def _put(self, data: bytes) -> int:
        p = self.call("alloc", max(len(data), 1))
        self.mem.write(self.store, data, p)
        return p

    def _packed(self, value) -> bytes:
        value &= 0xFFFFFFFFFFFFFFFF
        ptr, n = value >> 32, value & 0xFFFFFFFF
        return bytes(self.mem.read(self.store, ptr, ptr + n))

    def _free(self, p, n):
        if "free" in self.f:
            try:
                self.call("free", p, max(n, 1))
            except ModuleError:
                pass

    def init(self, cfg: dict, out_len: int, in_len: int, inputs: bytes):
        """Start the device: its config, then the cycle buffers (inputs start as the image has them)."""
        if self.call("abi_version") != 1:
            raise ModuleError(f"{self.pkg.name}: abi_version() is not 1")
        b = json.dumps(cfg).encode()
        p = self._put(b)
        r = self.call("init", p, len(b), fuel=INIT_FUEL)
        self.init_steps = INIT_FUEL - self.store.get_fuel()
        if r != 0:
            raise ModuleError(f"{self.pkg.name}: init failed ({r}); see the module's log")
        self.out_len, self.in_len = out_len, in_len
        self.out_ptr = self.call("alloc", max(out_len, 1))
        self.in_ptr = self.call("alloc", max(in_len, 1))
        self.mem.write(self.store, inputs[:in_len], self.in_ptr)

    def terminals(self) -> dict:
        """The device's machine side: {"from": {"ptr", "len", "vars"}, "to": ...} ("from" the device to the machine).
        The cycle loop copies these buffers without further checks, so they are checked here."""
        self.terms = {}
        if "terminals" not in self.f:
            return self.terms
        try:
            t = json.loads(self._packed(self.call("terminals"))) or {}
            size = self.mem.data_len(self.store)
            for side in ("from", "to"):
                s = t.get(side) or {}
                ptr, n, rows = int(s.get("ptr") or 0), int(s.get("len") or 0), s.get("vars") or []
                if not n or not rows:
                    continue
                if not 0 < n <= TERMINALS_MAX or ptr <= 0 or ptr + n > size:
                    raise ValueError(f"{side}: bad buffer")
                names = set()
                for v in rows:
                    off, bits = v["bitoffset"], v["bitsize"]
                    if not isinstance(v["name"], str) or not v["name"] or v["name"] in names:
                        raise ValueError(f"{side}: bad or repeated name {v['name']!r}")
                    if not (isinstance(off, int) and isinstance(bits, int) and off >= 0 and bits > 0 and off + bits <= n * 8):
                        raise ValueError(f"{side}: {v['name']} lies outside the buffer")
                    names.add(v["name"])
                self.terms[side] = {"ptr": ptr, "len": n, "vars": rows}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            self.terms = {}
            raise ModuleError(f"{self.pkg.name}: terminals: {e}") from e
        return self.terms

    def transition(self, frm: int, to: int):
        r = self.call("transition", frm, to)
        if r != 0:
            raise ModuleError(f"{self.pkg.name}: transition {frm} -> {to} refused ({r})")

    def mailbox(self, req: dict) -> dict:
        b = json.dumps(req).encode()
        p = self._put(b)
        try:
            return json.loads(self._packed(self.call("mailbox", p, len(b))))
        finally:
            self._free(p, len(b))

    def settings(self, changes: dict):
        b = json.dumps(changes).encode()
        p = self._put(b)
        try:
            r = self.call("settings", p, len(b))
        finally:
            self._free(p, len(b))
        if r != 0:
            raise ModuleError(f"{self.pkg.name}: settings refused ({r}); see the module's log")

    def net_open(self, conn: int):
        r = self.call("net_open", conn)
        if r != 0:
            raise ModuleError(f"{self.pkg.name}: connection refused ({r})")

    def net_data(self, conn: int, data: bytes) -> bytes:
        p = self._put(data)
        try:
            return self._packed(self.call("net_data", conn, p, len(data)))
        finally:
            self._free(p, len(data))

    def net_close(self, conn: int):
        self.call("net_close", conn)

    def state(self):
        return json.loads(self._packed(self.call("state")) or b"null")


class NativeDevice(ctypes.Structure):
    _fields_ = [("ctx", ctypes.c_void_p), ("func", ctypes.c_void_p), ("mem", ctypes.c_void_p),
                ("args", ctypes.c_void_p), ("res", ctypes.c_void_p),
                ("out_ptr", ctypes.c_uint32), ("out_len", ctypes.c_uint32), ("in_ptr", ctypes.c_uint32),
                ("in_len", ctypes.c_uint32), ("out_off", ctypes.c_uint32), ("in_off", ctypes.c_uint32),
                ("from_ptr", ctypes.c_uint32), ("from_len", ctypes.c_uint32), ("from_off", ctypes.c_uint32),
                ("to_ptr", ctypes.c_uint32), ("to_len", ctypes.c_uint32), ("to_off", ctypes.c_uint32),
                ("fuel", ctypes.c_uint64), ("status", ctypes.c_int32)]


class CycleLoop:
    """The cycle calls of all running devices; the images are the simulator's bytearrays (no copies)."""

    def __init__(self, host: Host, devices: list, out_image: bytearray, in_image: bytearray, cycle_us: int,
                 from_image: bytearray = None, to_image: bytearray = None):
        """devices: (Instance, out_off, in_off, from_off, to_off) with the device's byte offsets in the images."""
        self.host, self.devices = host, devices
        self.out_c = (ctypes.c_uint8 * len(out_image)).from_buffer(out_image) if out_image else None
        self.in_c = (ctypes.c_uint8 * len(in_image)).from_buffer(in_image) if in_image else None
        self.from_c = (ctypes.c_uint8 * len(from_image)).from_buffer(from_image) if from_image else None
        self.to_c = (ctypes.c_uint8 * len(to_image)).from_buffer(to_image) if to_image else None
        self.out_image, self.in_image = out_image, in_image
        self.calls = []
        for inst, *_ in devices:
            fc = FastCall(host, inst.store, inst.f["cycle"], 5)
            for i, v in enumerate((inst.out_ptr, inst.out_len, inst.in_ptr, inst.in_len, cycle_us)):
                fc.params[i].of.i32 = v
            self.calls.append(fc)
        self.native = None
        if os.path.exists(NATIVE_LIB):
            try:
                self._native(cycle_us)
            except (OSError, RuntimeError) as e:
                self.native = None
                self.native_error = str(e)
        self.mode = "native" if self.native else "python"

    def _native(self, cycle_us):
        lib = ctypes.CDLL(NATIVE_LIB)
        if lib.cy_device_size() != ctypes.sizeof(NativeDevice):
            raise RuntimeError("_cycle.so does not match this host")
        ffi = self.host.ffi
        addr = lambda name: ctypes.cast(getattr(ffi.dll, name), ctypes.c_void_p)   # raw C functions of libwasmtime
        lib.cy_init(addr("wasmtime_context_set_fuel"), addr("wasmtime_func_call"), addr("wasmtime_memory_data"),
                    addr("wasmtime_error_delete"), addr("wasm_trap_delete"))
        lib.cy_cycle.argtypes = [ctypes.c_void_p, ctypes.c_int] + [ctypes.c_void_p] * 4
        lib.cy_cycle.restype = ctypes.c_int
        n = len(self.devices)
        self.devs = (NativeDevice * max(n, 1))()
        for i, ((inst, out_off, in_off, from_off, to_off), fc) in enumerate(zip(self.devices, self.calls)):
            d = self.devs[i]
            d.ctx = ctypes.cast(inst.store._context(), ctypes.c_void_p)
            d.func = ctypes.addressof(inst.f["cycle"]._func)
            d.mem = ctypes.addressof(inst.mem._memory)
            d.args, d.res = ctypes.addressof(fc.params), ctypes.addressof(fc.results)
            d.out_ptr, d.out_len, d.in_ptr, d.in_len = inst.out_ptr, inst.out_len, inst.in_ptr, inst.in_len
            d.out_off, d.in_off = out_off, in_off
            f, t = inst.terms.get("from"), inst.terms.get("to")
            if f:
                d.from_ptr, d.from_len, d.from_off = f["ptr"], f["len"], from_off
            if t:
                d.to_ptr, d.to_len, d.to_off = t["ptr"], t["len"], to_off
            d.fuel, d.status = inst.pkg.cycle_fuel, 0
        self.native = lib

    def cycle(self) -> list:
        """One bus cycle; returns the devices that failed in it: [(Instance, reason)]."""
        failed = []
        if self.native:
            if self.native.cy_cycle(self.devs, len(self.devices), self.out_c, self.in_c, self.from_c, self.to_c):
                for i, (inst, *_) in enumerate(self.devices):
                    st = self.devs[i].status
                    if st and not inst.failed:
                        inst.failed = "cycle: trap (step budget, memory or a fault in the module)" if st == 1 \
                            else "cycle: wasmtime error"
                        failed.append((inst, inst.failed))
            return failed
        for (inst, out_off, in_off, from_off, to_off), fc in zip(self.devices, self.calls):
            if inst.failed:
                continue
            try:
                base = ctypes.addressof(inst.mem.data_ptr(inst.store).contents)
                ctypes.memmove(base + inst.out_ptr, ctypes.addressof(self.out_c) + out_off, inst.out_len)
                f, t = inst.terms.get("from"), inst.terms.get("to")
                if t:
                    ctypes.memmove(base + t["ptr"], ctypes.addressof(self.to_c) + to_off, t["len"])
                inst.store.set_fuel(inst.pkg.cycle_fuel)
                fc()
                base = ctypes.addressof(inst.mem.data_ptr(inst.store).contents)
                ctypes.memmove(ctypes.addressof(self.in_c) + in_off, base + inst.in_ptr, inst.in_len)
                if f:
                    ctypes.memmove(ctypes.addressof(self.from_c) + from_off, base + f["ptr"], f["len"])
            except Exception as e:
                inst.failed = f"cycle: {e}".splitlines()[0]
                failed.append((inst, inst.failed))
        return failed

    def close(self):
        """Release the image buffers (a bytearray cannot change size while ctypes holds it)."""
        self.out_c = self.in_c = self.from_c = self.to_c = None
        self.native = None
