# SPDX-License-Identifier: MIT

"""The simulated EtherCAT master: answers every access with what the recorded master answered, and logs it.

Sim holds the logic and needs no Data Layer library (unit tests run it directly):
  read(path, args)   -> Answer       recorded value, written value, process image value, or an answer computed
                                     from the recorded drives (slave_online_info, SoE parameters, CoE objects)
  write(path, value) -> Answer       stored; later reads of the node return it
  create/remove      -> Answer       accepted where the recorded metadata allows it
Every call is appended to the access log (log(), log_since()) and to a JSON-lines file.

app/dlnodes.py connects Sim to the Data Layer (nodes, types, realtime areas).
"""

import collections
import json
import threading
import time

from app import shm
from app.soe_drive import SoeDrive

MASTER = "fieldbuses/ethercat/master/instances/ethercatmaster/"
RT = MASTER + "realtime_data/"
AREA_NODES = ("", "/info", "/map", "/maps-custom")   # served by the library for the memory owner


class Answer:
    """result: Data Layer result name ("OK", "INVALID_ADDRESS", ...); kind: "fbs" (bytes, type), "json"
    (value converted with type), "simple" (vtype, value) or None; note: what the log shows about it."""

    def __init__(self, result="OK", kind=None, value=None, type_address="", vtype="", note=""):
        self.result, self.kind, self.value = result, kind, value
        self.type_address, self.vtype, self.note = type_address, vtype, note

    def show(self) -> str:
        if self.note:
            return self.note
        if self.kind == "json" or self.kind == "simple":
            return _short(self.value)
        if self.kind == "fbs":
            return f"recorded value ({len(self.value)} bytes {self.type_address})"
        return ""


def _short(value, n=300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    return text if len(text) <= n else text[:n] + f"... ({len(text)} chars)"


def autoinc_pos(request: dict, slaves: dict):
    """The bus position a request addresses (autoincrement or fixed EtherCAT address), or None."""
    t, a = request.get("addressType"), request.get("address")
    if not isinstance(a, int):
        return None
    if t == "autoincrement":
        return (-a) & 0xFFFF
    if t in ("fixedphysical", "fixed", "configured", "ethercat", "station"):
        for pos, info in slaves.items():
            if info.get("ethercatAddr") == a:
                return pos
    return None


class Sim:

    def __init__(self, recording, log_file: str = None, log_size=20000, clock=time.time):
        self.rec = recording
        self.clock = clock
        self.lock = threading.RLock()
        self.written = {}                 # path -> value written (JSON form), served on later reads
        self.soe_written = {}             # (pos, idn) -> bytes
        self.sdo_written = {}             # (pos, index, sub) -> bytes
        self.entries = collections.deque(maxlen=log_size)
        self.count = 0
        self.counts = collections.Counter()           # (op, path) -> calls
        self.log_file = open(log_file, "a", encoding="utf-8") if log_file else None
        self.areas = self._areas()        # "input"/"output" -> {"size", "type", "vars", "revision", "map_fbs"}
        self.images = {k: bytearray(a["size"]) for k, a in self.areas.items()}
        self._seed_images()
        self.drives = self._drives()      # bus position -> SoeDrive

    def _drives(self) -> dict:
        """A simulated SoE drive for every recorded device with SoE parameters; its process data found by the
        device name (slave_config_info) as the prefix of the variable names."""
        out = {}
        for pos in sorted({p for p, _ in self.rec.soe}):
            info = next((c.get("response") or {} for k, c in self.rec.calls.items()
                         if k[0] == "device_access/slave_config_info" and k[1] == pos and "response" in c), {})
            name = info.get("slaveName", "")
            variables = {n: (k, v) for k, a in self.areas.items() for n, v in a["vars"].items()
                         if name and n.startswith(name + "/")}
            out[pos] = SoeDrive(pos, name, self.rec.soe, variables)
        return out

    def cycle(self):
        """One bus cycle of the simulated devices (called by the realtime loop between its area copies)."""
        with self.lock:
            for d in self.drives.values():
                d.cycle(self.images, shm.get, shm.put)

    # --- access log ------------------------------------------------------------------------------------

    def log(self, op: str, path: str, args=None, answer: Answer = None, **extra):
        with self.lock:
            self.count += 1
            self.counts[(op, path)] += 1
            e = {"n": self.count, "t": round(self.clock(), 3), "op": op, "path": path}
            if args is not None:
                e["args"] = args
            if answer is not None:
                e["result"] = answer.result
                shown = answer.show()
                if shown:
                    e["answer"] = shown
            e.update(extra)
            self.entries.append(e)
            if self.log_file:
                self.log_file.write(json.dumps(e) + "\n")
                self.log_file.flush()
            return e

    def log_since(self, n: int, limit=2000) -> list:
        with self.lock:
            return [e for e in self.entries if e["n"] > n][:limit]

    def clear_log(self):
        with self.lock:
            self.entries.clear()
            self.counts.clear()

    def summary(self) -> list:
        """Calls per (operation, path), most frequent first."""
        with self.lock:
            return [{"op": op, "path": p, "calls": c} for (op, p), c in self.counts.most_common()]

    def close(self):
        if self.log_file:
            self.log_file.close()
            self.log_file = None

    # --- nodes -------------------------------------------------------------------------------------------

    def served_paths(self) -> list:
        """The recorded node paths the app registers (the realtime areas themselves come from the library)."""
        area_paths = {RT + k + s for k in self.areas for s in AREA_NODES}
        return sorted(p for p in self.rec.nodes if p and p not in area_paths)

    def ops(self, path: str) -> dict:
        return (self.rec.nodes.get(path) or {}).get("ops") or {}

    def read(self, path: str, args=None) -> Answer:
        a = self._read(path, args)
        self.log("read", path, args, a)
        return a

    def _read(self, path, args):
        node = self.rec.nodes.get(path)
        if node is None:
            return Answer("INVALID_ADDRESS", note="not a recorded node")
        var = self._rt_var(path)
        if var is not None:
            area, v = var
            with self.lock:
                value = shm.get(self.images[area], v)
            return Answer("OK", "simple", value, vtype=node.get("vtype") or "", note=f"process image: {value}")
        if args is not None:
            computed = self._computed(path, args)
            if computed is not None:
                return computed
        with self.lock:
            if path in self.written:
                return self._json_answer(path, self.written[path], "readType", "written value")
        if node.get("read_result") != "OK":
            return Answer(node.get("read_result") or "FAILED",
                          note="recorded result" + (" (call with arguments not simulated)" if args is not None else ""))
        if node.get("fbs") is not None:
            return Answer("OK", "fbs", node["fbs"], self.rec.ref(path, "readType") or node.get("type", ""))
        return Answer("OK", "simple", node.get("json"), vtype=node.get("vtype", ""))

    def _json_answer(self, path, value, ref, note=""):
        t = self.rec.ref(path, ref) or self.rec.ref(path, "readType")
        if t:
            return Answer("OK", "json", value, t, note=note and f"{note}: {_short(value)}")
        return Answer("OK", "simple", value, vtype=(self.rec.nodes.get(path) or {}).get("vtype", ""),
                      note=note and f"{note}: {_short(value)}")

    def write(self, path: str, value) -> Answer:
        node = self.rec.nodes.get(path)
        if node is None:
            a = Answer("INVALID_ADDRESS", note="not a recorded node")
        else:
            var = self._rt_var(path)
            if var is not None:
                try:
                    with self.lock:
                        shm.put(self.images[var[0]], var[1], value)
                    a = Answer("OK", "simple", value, vtype=node.get("vtype", ""), note="process image updated")
                except (ValueError, TypeError) as e:
                    a = Answer("INVALID_VALUE", note=str(e))
            else:
                a = self._computed_write(path, value)
                if a is None:
                    with self.lock:
                        self.written[path] = value
                    a = self._json_answer(path, value, "writeType", "stored")
        self.log("write", path, value, a)
        return a

    def create(self, path: str, value) -> Answer:
        allowed = self.ops(path).get("create")
        a = Answer("OK", note="accepted, nothing simulated") if allowed else Answer("UNSUPPORTED", note="not creatable")
        self.log("create", path, value, a)
        return a

    def remove(self, path: str) -> Answer:
        allowed = self.ops(path).get("delete")
        a = Answer("OK", note="accepted, nothing simulated") if allowed else Answer("UNSUPPORTED", note="not removable")
        self.log("remove", path, None, a)
        return a

    # --- reads with arguments: answers from the recorded bus ---------------------------------------------

    def _computed(self, path, args):
        sub = path[len(MASTER):] if path.startswith(MASTER) else ""
        req = (args or {}).get("request") if isinstance(args, dict) else None
        if not isinstance(req, dict):
            return None
        pos = autoinc_pos(req.get("addressedRequest", req), self.rec.slaves)
        if (sub in ("device_access/slave_online_info", "device_access/soe/parameter") or sub.startswith("device_access/coe/")
                or any(k[0] == sub for k in self.rec.calls)):
            if pos is None or pos not in self.rec.slaves:
                return Answer("FAILED", note="no device at this address (Ecat: Device not found)")
        t = self.rec.ref(path, "readType")
        c = self._call(sub, pos, req, "read")
        if c is not None and sub != "device_access/slave_online_info":
            return self._call_answer(c, pos, t)
        if sub == "device_access/slave_online_info":
            return Answer("OK", "json", {"response": self.rec.slaves[pos]}, t, note=f"online info of position {pos}")
        if sub == "device_access/soe/parameter":
            idn, flags = req.get("idn"), req.get("elementFlags")
            p = self.rec.soe.get((pos, idn))
            if p is None:
                return Answer("FAILED", note=f"{idn_text(idn)}: Ecat SoE: Does not exist (not in the recording)")
            drive = self.drives.get(pos)
            if flags == "value":
                data = self.soe_written.get((pos, idn), p["value"])
            elif flags == "attribute":
                data = p["attribute"]
            elif flags == "dataState" and drive and drive.is_command(idn):
                with self.lock:
                    state = drive.data_state(idn)
                data = [state, 0]
            else:
                e = self.rec.soe_elements.get((pos, idn, flags))
                if e is None:
                    return Answer("FAILED", note=f"{idn_text(idn)}: element {flags} not recorded")
                if "error" in e:
                    return Answer("FAILED", note=f"{idn_text(idn)} {flags}: {e['error']} (as the real master answered)")
                data = e["data"]
            if data is None:
                return Answer("FAILED", note=f"{idn_text(idn)} {flags}: not readable on the real drive either")
            return Answer("OK", "json", {"response": {"elementFlags": flags, "data": list(data)}}, t,
                          note=f"{idn_text(idn)} {flags}: {bytes(data).hex(' ').upper()}")
        if sub == "device_access/coe/object_dictionary_list":
            r = self.rec.coe_lists.get((pos, req.get("listType")))
            return Answer("OK", "json", {"response": r}, t, note=f"CoE list {req.get('listType')}") if r is not None \
                else Answer("FAILED", note="not recorded")
        if sub == "device_access/coe/object_description":
            r = self.rec.coe_objects.get((pos, req.get("objectIndex")))
            return Answer("OK", "json", {"response": r}, t, note=f"CoE {req.get('objectIndex', 0):#06x}") \
                if r is not None else Answer("FAILED", note="not recorded")
        if sub in ("device_access/coe/entry_description", "device_access/coe/sdo"):
            key = (pos, req.get("objectIndex"), req.get("subIndex"))
            e = self.rec.coe_entries.get(key)
            where = f"CoE {key[1] or 0:#06x}:{key[2]}"
            if e is None:
                return Answer("FAILED", note=f"{where}: not recorded")
            if sub.endswith("entry_description"):
                return Answer("OK", "json", {"response": e["desc"]}, t, note=where) if e["desc"] is not None \
                    else Answer("FAILED", note=f"{where}: no description recorded")
            data = self.sdo_written.get(key, e["value"])
            if data is None:
                return Answer("FAILED", note=f"{where}: not readable on the real device either")
            return Answer("OK", "json", {"response": {"data": list(data)}}, t,
                          note=f"{where}: {bytes(data).hex(' ').upper()}")
        return None

    def _call(self, sub, pos, req, method):
        """The recorded answer to a device call: same call, device, other request fields and method."""
        extra = {k: v for k, v in req.items() if k not in ("addressType", "address", "addressedRequest")}
        return self.rec.calls.get((sub, pos, json.dumps(extra, sort_keys=True), method))

    def _call_answer(self, c, pos, t):
        if "error" in c:
            return Answer("FAILED", note=f"position {pos}: {c['error']} (as the real master answered)")
        return Answer("OK", "json", {"response": c["response"]}, t or c.get("type", ""),
                      note=f"position {pos}: {_short(c['response'], 200)}")

    def _computed_write(self, path, value):
        sub = path[len(MASTER):] if path.startswith(MASTER) else ""
        req = (value or {}).get("request") if isinstance(value, dict) else None
        if not isinstance(req, dict):
            return None
        pos = autoinc_pos(req.get("addressedRequest", req), self.rec.slaves)
        t = self.rec.ref(path, "writeType") or self.rec.ref(path, "readType")
        c = self._call(sub, pos, req, "write")       # methods the master serves on write (slave_variables/config_info)
        if c is not None:
            return self._call_answer(c, pos, self.rec.ref(path, "readType") or t)
        if sub == "device_access/soe/parameter":
            idn = req.get("idn")
            if (pos, idn) not in self.rec.soe:
                return Answer("FAILED", note=f"{idn_text(idn)}: Ecat SoE: Does not exist (not in the recording)")
            data = bytes(req.get("data") or [])
            drive = self.drives.get(pos)
            with self.lock:
                self.soe_written[(pos, idn)] = data
                done = drive.write_command(idn, data) if drive and drive.is_command(idn) else None
            note = f"{idn_text(idn)} := {data.hex(' ').upper()}" + (f" (command {done})" if done else "")
            return Answer("OK", "json", value, t, note=note)
        if sub == "device_access/coe/sdo":
            key = (pos, req.get("objectIndex"), req.get("subIndex"))
            if key not in self.rec.coe_entries:
                return Answer("FAILED", note="not recorded")
            with self.lock:
                self.sdo_written[key] = bytes(req.get("data") or [])
            return Answer("OK", "json", value, t, note=f"CoE {key[1]:#06x}:{key[2]} := {bytes(req.get('data') or []).hex(' ').upper()}")
        return None

    # --- process images -------------------------------------------------------------------------------

    def _areas(self) -> dict:
        out = {}
        for k in ("input", "output"):
            info = (self.rec.nodes.get(RT + k + "/info") or {}).get("json_value")
            m = (self.rec.nodes.get(RT + k + "/map") or {})
            if not info or not m.get("fbs"):
                continue
            out[k] = {"size": info["sizeBytes"], "type": shm.INPUT if info["type"] == "Input" else shm.OUTPUT,
                      "vars": {v["name"]: v for v in m["json_value"]["variables"]},
                      "revision": m["json_value"].get("revision", 0), "map_fbs": m["fbs"]}
        return out

    def _rt_var(self, path):
        for k, a in self.areas.items():
            prefix = RT + k + "/data/"
            if path.startswith(prefix) and path[len(prefix):] in a["vars"]:
                return k, a["vars"][path[len(prefix):]]
        return None

    def _seed_images(self):
        """Start values: what the real master's process data nodes showed when recorded."""
        for k, a in self.areas.items():
            for name, v in a["vars"].items():
                node = self.rec.nodes.get(RT + k + "/data/" + name)
                if node and node.get("read_result") == "OK" and node.get("json") is not None:
                    try:
                        shm.put(self.images[k], v, node["json"])
                    except (ValueError, TypeError, KeyError):
                        pass

    def image(self, area: str) -> bytes:
        with self.lock:
            return bytes(self.images[area])

    def set_image(self, area: str, data: bytes):
        with self.lock:
            self.images[area][:] = data

    def output_changes(self, old: bytes, new: bytes) -> dict:
        """Output variables whose value differs between two images: name -> (old, new)."""
        out = {}
        for name, v in self.areas.get("output", {}).get("vars", {}).items():
            a, b = shm.get(old, v), shm.get(new, v)
            if a != b:
                out[name] = (a, b)
        return out

    def variables(self, area: str) -> list:
        with self.lock:
            img = bytes(self.images[area])
        return [{"name": n, "bitoffset": v["bitoffset"], "bitsize": v["bitsize"], "type": v.get("type", ""),
                 "value": shm.get(img, v)} for n, v in sorted(self.areas[area]["vars"].items(),
                                                              key=lambda x: x[1]["bitoffset"])]


def idn_text(idn) -> str:
    if not isinstance(idn, int):
        return str(idn)
    return f"{'P' if idn & 0x8000 else 'S'}-{(idn >> 12) & 7}-{idn & 0xFFF:04d}"
