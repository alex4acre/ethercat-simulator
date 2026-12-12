# SPDX-License-Identifier: MIT

"""Sim on the ctrlX Data Layer: the recorded master's types and nodes at their own addresses, the two realtime
areas (owned through app/shm.py), and the cyclic copy between the areas and Sim's process images, on an own timer.
With the realtime bundle the areas and the cycle are there instead (app/rtbundle.py, Nodes).

Also registers a catch-all node under fieldbuses/ethercat/master/** so accesses to paths the recording doesn't
have are logged too (answered DL_INVALID_ADDRESS, as the real master would).
"""

import json
import threading
import time

from app import fbs, shm
from app.sim import RT

CATCH_ALL = "fieldbuses/ethercat/master/**"


class DlNodes:

    def __init__(self, sim, system, provider, log=print, cycle_ms=4.0):
        import ctrlxdatalayer  # noqa: F401  (loads the library)
        from ctrlxdatalayer.provider_node import ProviderNode, ProviderNodeCallbacks
        from ctrlxdatalayer.variant import Result, Variant, VariantType
        self.Result, self.Variant, self.VariantType = Result, Variant, VariantType
        self._ProviderNode, self._Callbacks = ProviderNode, ProviderNodeCallbacks
        self.sim, self.system, self.provider, self.log = sim, system, provider, log
        self.conv = system.json_converter()
        self.cycle_ms = cycle_ms
        self._logged, self._window, self._suppressed = 0, 0.0, 0
        self.type_variants = {}          # address -> Variant with the bfbs
        self.nodes = {}                  # address -> ProviderNode
        self.areas = {}                  # "input"/"output" -> shm.RtArea
        self.status = {"types": 0, "nodes": 0, "rejected": [], "areas": {}, "catch_all": "", "cycles": 0,
                       "rt_error": "", "trigger": "timer"}
        self._stop = threading.Event()
        self._thread = None

    # --- start / stop ----------------------------------------------------------------------------------

    def start(self):
        for address, bfbs in self.sim.rec.types.items():
            if address.startswith("types/datalayer/"):
                continue                          # the broker's own types
            v = self.Variant()
            v.set_flatbuffers(bytearray(bfbs))           # the library needs a writable buffer
            self.type_variants[address] = v
            r = self.provider.register_type_variant(address, v)
            if r == self.Result.OK:
                self.status["types"] += 1
            else:
                self.log(f"type {address}: {r.name}")
        for path in self.sim.served_paths():
            self._register(path)
        self._create_areas()
        r = self._register(CATCH_ALL)
        self.status["catch_all"] = "registered" if r == self.Result.OK else r.name
        self.log(f"Serving {self.status['types']} types, {self.status['nodes']} nodes, realtime areas: "
                 f"{self.status['areas']}, catch-all: {self.status['catch_all']}")
        self._run()

    def _create_areas(self):
        for k, a in self.sim.areas.items():
            try:
                map_fbs = a.get("map_fbs") or fbs.memory_map(a["map_json"])
                self.areas[k] = shm.RtArea(self.system.factory(), self.provider, a["base"], a["size"], a["type"],
                                           map_fbs, a["revision"])
                self.status["areas"][k] = f"{a['size']} bytes, {len(a['vars'])} variables"
            except Exception as e:
                self.status["areas"][k] = f"not created: {e}"
                self.log(str(e))

    def _run(self):
        if self.areas:
            self._thread = threading.Thread(target=self._cycle, name="rt", daemon=True)
            self._thread.start()

    def _register(self, address):
        cbs = self._Callbacks(self.on_create, self.on_remove, self.on_browse, self.on_read, self.on_write,
                              self.on_metadata)
        node = self._ProviderNode(cbs)
        r = self.provider.register_node(address, node)
        if r == self.Result.OK:
            self.nodes[address] = node
            if address != CATCH_ALL:
                self.status["nodes"] += 1
        else:
            self.log(f"node {address}: {r.name}")
            self.status["rejected"].append(address)
        return r

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(2)
        for address in list(self.nodes):
            self.provider.unregister_node(address)
        self.nodes.clear()
        for a in self.areas.values():
            a.close()
        self.areas.clear()
        for address in self.type_variants:
            self.provider.unregister_type(address)

    # --- realtime ---------------------------------------------------------------------------------------

    def _cycle(self):
        """Every cycle: to_devices area -> Sim; simulated devices update the images; Sim's input and from_devices
        images -> their areas; output area -> Sim's output image, changes logged."""
        last_out = self.sim.image("output") if "output" in self.areas else b""
        last_to = self.sim.image("to_devices") if "to_devices" in self.areas else b""
        due = time.monotonic()
        while not self._stop.is_set():
            try:
                if "to_devices" in self.areas:   # the machine side first, so it is in this cycle's inputs
                    to = self.areas["to_devices"].read()
                    if to != last_to:            # unchanged: values set through the nodes or the page stay
                        self.sim.set_image("to_devices", to)
                        last_to = to
                self.sim.cycle()                 # simulated devices: status word, actual values, commands, I/O
                for k in ("input", "from_devices"):
                    if k in self.areas:
                        self.areas[k].write(self.sim.image(k))
                if "output" in self.areas:
                    out = self.areas["output"].read()
                    if out != last_out:
                        self.sim.set_image("output", out)
                        self.log_outputs(last_out, out)
                        last_out = out
                self.status["cycles"] += 1
                self.status["rt_error"] = ""
            except Exception as e:
                if self.status["rt_error"] != str(e):
                    self.log(f"realtime: {e}")
                self.status["rt_error"] = str(e)
            due += self.cycle_ms / 1000.0        # may change while running (core.update_cycle)
            delay = due - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
            else:
                due = time.monotonic()           # late: go on from now, no burst

    def log_outputs(self, old: bytes, new: bytes):
        """What MOTION or the PLC changed in the output area, at most 50 entries a second."""
        now = time.monotonic()
        if now - self._window >= 1.0:
            if self._suppressed:
                self.sim.log("rt-output", RT + "output", None, None,
                             note=f"{self._suppressed} more changes in the last second not logged")
            self._logged, self._window, self._suppressed = 0, now, 0
        if self._logged >= 50:
            self._suppressed += 1
            return
        self._logged += 1
        self.sim.log("rt-output", RT + "output",
                     {n: {"from": a, "to": b} for n, (a, b) in self.sim.output_changes(old, new).items()}, None)

    # --- conversions -------------------------------------------------------------------------------------

    def _to_python(self, address, data, ref="readType"):
        """A Variant from a caller -> JSON-like Python (None for an empty one)."""
        if data is None:
            return None
        t = data.get_type()
        if t.value == 0:                          # empty (the library spells it UNKNON)
            return None
        if t == self.VariantType.FLATBUFFERS:
            ty = self.type_variants.get(self.sim.rec.ref(address, ref) or self.sim.rec.ref(address, "readType"))
            if ty is None:
                return {"flatbuffers": bytes(data.get_flatbuffers()).hex()}
            r, j = self.conv.converter_generate_json_complex(data, ty, -1)
            with j:
                return json.loads(j.get_string()) if r == self.Result.OK else {"unconvertible": r.name}
        r, j = self.conv.converter_generate_json_simple(data, -1)
        with j:
            if r != self.Result.OK:
                return {"unconvertible": r.name}
            v = json.loads(j.get_string())           # {"type": "int16", "value": 5}
            return v["value"] if isinstance(v, dict) and set(v) == {"type", "value"} else v

    def _variant(self, answer):
        """Answer -> (Result, Variant or None)."""
        res = getattr(self.Result, answer.result, self.Result.FAILED)
        if answer.result != "OK" or answer.kind is None:
            return res, None
        v = self.Variant()
        if answer.kind == "fbs":
            v.set_flatbuffers(bytearray(answer.value))
            return res, v
        if answer.kind == "json":
            v.close()
            ty = self.type_variants.get(answer.type_address)
            if ty is None:
                self.log(f"no type {answer.type_address!r} to convert the answer with")
                return self.Result.FAILED, None
            r, out, err = self.conv.parse_json_complex(json.dumps(answer.value), ty)
            with err:
                if r != self.Result.OK:
                    self.log(f"answer for {answer.type_address} not convertible: {r.name} {err.get_string() or ''}")
                    out.close()
                    return self.Result.FAILED, None
            return res, out
        setter = getattr(v, "set_" + (answer.vtype or "").lower(), None)
        if setter is None:
            v.close()
            r, out, err = self.conv.parse_json_simple(json.dumps(answer.value))
            err.close()
            if r != self.Result.OK:
                out.close()
                return self.Result.FAILED, None
            return res, out
        setter(answer.value)
        return res, v

    def _reply(self, cb, answer):
        res, v = self._variant(answer)
        try:
            cb(res, v)
        finally:
            if v is not None:
                v.close()

    # --- callbacks ----------------------------------------------------------------------------------------

    def on_read(self, userdata, address, data, cb):
        try:
            self._reply(cb, self.sim.read(address, self._to_python(address, data)))
        except Exception as e:
            self.log(f"read {address}: {e}")
            cb(self.Result.FAILED, None)

    def on_write(self, userdata, address, data, cb):
        try:
            self._reply(cb, self.sim.write(address, self._to_python(address, data, "writeType")))
        except Exception as e:
            self.log(f"write {address}: {e}")
            cb(self.Result.FAILED, None)

    def on_create(self, userdata, address, data, cb):
        a = self.sim.create(address, self._to_python(address, data, "createType"))
        cb(getattr(self.Result, a.result, self.Result.FAILED), None)

    def on_remove(self, userdata, address, cb):
        a = self.sim.remove(address)
        cb(getattr(self.Result, a.result, self.Result.FAILED), None)

    def _meta(self, node):
        if node and not node.get("meta") and node.get("meta_json"):
            node["meta"] = fbs.metadata(node["meta_json"])          # built once, on first use
        return node.get("meta") if node else None

    def on_metadata(self, userdata, address, cb):
        node = self.sim.nodes.get(address)
        self._meta(node)
        self.sim.log("metadata", address, None, None, result="OK" if node and node.get("meta") else "INVALID_ADDRESS")
        if not node or not node.get("meta"):
            cb(self.Result.INVALID_ADDRESS, None)
            return
        with self.Variant() as v:
            v.set_flatbuffers(bytearray(node["meta"]))
            cb(self.Result.OK, v)

    def on_browse(self, userdata, address, cb):
        node = self.sim.nodes.get(address)
        self.sim.log("browse", address, None, None, result="OK" if node else "INVALID_ADDRESS")
        if node is None:
            cb(self.Result.INVALID_ADDRESS, None)
            return
        with self.Variant() as v:
            v.set_array_string(list(node.get("browse") or []))
            cb(self.Result.OK, v)
