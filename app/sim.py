# SPDX-License-Identifier: MIT

"""The simulated EtherCAT master: answers every access and logs it.

With a bus (app/eni.py, from an ENI) everything that depends on the bus is built by app/master.py: realtime areas,
memory maps, the data nodes, device configuration/online/DC info, counts, checksums. The recording supplies the rest
of the master's tree (types, admin nodes) and, for devices that match a recorded one (name + identity), their
recorded mailbox answers until the device modules take that over.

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

from app import machine, shm
from app.master import Master
from app.soe_drive import SoeDrive

MASTER = "fieldbuses/ethercat/master/instances/ethercatmaster/"
RT = MASTER + "realtime_data/"
AREA_NODES = ("", "/info", "/map", "/maps-custom")   # served by the library for the memory owner
STATE_NODE = MASTER + "admin/fieldbus_status/master_state"
CONFIG_NODE = MASTER + "admin/fieldbus_config"
ESM = {"init": 1, "preop": 2, "bootstrap": 3, "safeop": 4, "op": 8}      # EtherCAT states (Master/States.*)
ESM_NAME = {v: k for k, v in ESM.items()}
MAILBOX = ("device_access/soe/", "device_access/coe/")      # need at least PreOp
# Not confirmed on the real master: its error texts for these two cases (docs/design-0.2.md 12)
NO_MAILBOX = "Ecat: Invalid state (the device is in Init: no mailbox)"


# CoE requests a device module answers (modules/sdk/coe.rs)
COE_NODES = ("device_access/coe/sdo", "device_access/coe/object_dictionary_list", "device_access/coe/object_description",
             "device_access/coe/entry_description")


def _coe_text(node: str, req: dict) -> str:
    """A CoE request for the access log."""
    if node == "object_dictionary_list":
        return f"CoE list {req.get('listType', 'length')}"
    what = f"CoE 0x{req.get('objectIndex') or 0:04X}"
    if node != "object_description":
        what += f":{req.get('subIndex') or 0}" + (" complete" if "completeAccess" in str(req.get("flags", "")) else "")
    return what + ("" if node == "sdo" else " " + node.split("_")[0] + " description")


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

    def __init__(self, recording, log_file: str = None, log_size=20000, clock=time.time, bus=None,
                 data_dir: str = None, builtin_dir: str = None, app_log=print, cache_dir: str = None, hybrid=None):
        """hybrid: the names of the simulated devices; the real master has the bus then, and this class only holds the process
        images, the modules and the machine side."""
        self.hybrid = hybrid
        if hybrid is not None:
            self.al = {}
        self.rec = recording
        self.master = Master(bus) if bus is not None else None
        self.nodes = dict(recording.nodes)         # path -> node (recorded, or generated from the bus)
        self.generated = {}                        # path -> JSON value built from the bus
        self.slaves = dict(recording.slaves)       # bus position -> {"ethercatAddr", ...} for addressing
        self.rec_pos = {p: p for p in recording.slaves}   # bus position -> recorded position (same device)
        self.state = {"currentState": "op", "requestedState": "op"}    # the master's state (simulated: no delay)
        self.al = {p: 8 for p in self.slaves}      # bus position -> the device's EtherCAT state
        self.pending_config = None         # (eni, ini) downloaded in Init, applied when Op is requested
        self.on_download = None            # core: save a downloaded ENI (eni, ini) -> error text or ""
        self.on_restart = None             # core: rebuild the bus with the downloaded ENI (asynchronously)
        if self.master:
            self._apply_bus()
            self.al = {p: 8 for p in self.slaves}
        self.clock = clock
        self.lock = threading.RLock()
        self.written = {}                 # path -> value written (JSON form), served on later reads
        self.soe_written = {}             # (pos, idn) -> bytes
        self.sdo_written = {}             # (pos, index, sub) -> bytes
        self.entries = collections.deque(maxlen=log_size)
        self.count = 0
        self.counts = collections.Counter()           # (op, path) -> calls
        self.log_file = open(log_file, "a", encoding="utf-8") if log_file else None
        self.areas = self._areas()        # "input"/"output" -> {"size", "type", "vars", "revision", "map_fbs"|"map_json"}
        self.images = {k: bytearray(a["size"]) for k, a in self.areas.items()}
        self._seed_images()
        self.devices = None               # app/devices.py: the device modules (with a bus and wasmtime)
        if self.master and (data_dir or builtin_dir):
            from app.devices import DeviceSet
            self.devices = DeviceSet(self.master, self.images, data_dir, builtin_dir, log=app_log, cache_dir=cache_dir, only=hybrid)
            self.areas.update(self.devices.areas)          # the machine side: from_devices, to_devices
            self.nodes.update({p: dict(n, kind="node", meta=None) for p, n in machine.nodes(self.areas).items()})
            self._set_valid()
        if hybrid is not None:
            self.al = {d.position: 1 for d in bus.devices if d.name in hybrid}
            self._set_valid()
        self.drives = {} if hybrid is not None else self._drives()      # bus position -> SoeDrive (0.1.2 behaviour, devices without a module)

    def _recorded_config(self, rpos) -> dict:
        return next((c.get("response") or {} for k, c in self.rec.calls.items()
                     if k[0] == "device_access/slave_config_info" and k[1] == rpos and "response" in c), {})

    def _drives(self) -> dict:
        """A simulated SoE drive for every device with recorded SoE parameters; its process data found by the
        device name as the prefix of the variable names."""
        out = {}
        recorded = {p for p, _ in self.rec.soe}
        for pos, rpos in sorted(self.rec_pos.items()):
            if rpos not in recorded or (self.devices and self.devices.simulated(pos)):
                continue
            name = self._recorded_config(rpos).get("slaveName", "")
            variables = {n: (k, v) for k, a in self.areas.items() for n, v in a["vars"].items()
                         if name and n.startswith(name + "/")}
            params = {(pos, idn): p for (rp, idn), p in self.rec.soe.items() if rp == rpos}
            out[pos] = SoeDrive(pos, name, params, variables)
        return out

    # --- the bus from the ENI ------------------------------------------------------------------------------

    def _apply_bus(self):
        m = self.master
        data_roots = tuple(RT + a + "/data/" for a in ("input", "output"))
        for p in [p for p in self.nodes if p.startswith(data_roots)]:
            del self.nodes[p]
        for path, node in m.data_nodes().items():
            if path in self.nodes and path.endswith("/data"):
                self.nodes[path] = dict(self.nodes[path], browse=node["browse"])
            else:
                self.nodes[path] = dict(node, kind="node", meta=None)
        for sub, value in m.master_nodes().items():
            if MASTER + sub in self.nodes:
                self.generated[MASTER + sub] = value
        self.slaves = {d.position: {"ethercatAddr": d.phys_addr} for d in m.bus.devices}
        recorded = {}
        for rpos in self.rec.slaves:
            c = self._recorded_config(rpos)
            ident = c.get("slaveIdentity") or {}
            recorded[(c.get("slaveName"), ident.get("vendorId"), ident.get("productCode"))] = rpos
        self.rec_pos = {}
        for d in m.bus.devices:
            rpos = recorded.get((d.name, d.identity.get("vendorId"), d.identity.get("productCode")))
            if rpos is not None:
                self.rec_pos[d.position] = rpos

    def cycle(self):
        """One bus cycle of the simulated devices (called by the realtime loop between its area copies)."""
        with self.lock:
            if ESM.get(self.state["currentState"], 8) < ESM["safeop"]:
                return                     # no process data exchange below SafeOp
            if self.devices:
                self.devices.cycle()
            self.cycle_drives()

    def cycle_drives(self):
        """The drives without a module (with the lock held)."""
        for pos, d in self.drives.items():
            al = self.al.get(pos, 8)
            if al >= 4:                    # SafeOp: inputs only, the drive ignores the outputs
                d.cycle(self.images if al == 8 else dict(self.images, output=bytes(len(self.images["output"]))),
                        shm.get, shm.put)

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
        if self.devices:
            self.devices.close()
        if self.log_file:
            self.log_file.close()
            self.log_file = None

    # --- nodes -------------------------------------------------------------------------------------------

    def served_paths(self) -> list:
        """The recorded node paths the app registers (the realtime areas themselves come from the library)."""
        area_paths = {a["base"] + s for a in self.areas.values() for s in AREA_NODES}
        return sorted(p for p in self.nodes if p and p not in area_paths)

    def ops(self, path: str) -> dict:
        return (self.nodes.get(path) or {}).get("ops") or {}

    def read(self, path: str, args=None) -> Answer:
        a = self._read(path, args)
        self.log("read", path, args, a)
        return a

    def _read(self, path, args):
        node = self.nodes.get(path)
        if node is None:
            return Answer("INVALID_ADDRESS", note="not a recorded node")
        area = next((k for k in machine.SIDES if k in self.areas and path == self.areas[k]["base"] + "/data"), None)
        if area:
            return Answer("OK", "simple", list(self.image(area)), vtype="ARRAY_UINT8", note=f"{self.areas[area]['size']} bytes")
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
        if self.master and path == STATE_NODE:
            return self._json_answer(path, {"response": dict(self.state)}, "readType", "master state")
        if path in self.generated:
            return self._json_answer(path, self.generated[path], "readType", "from the ENI")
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
        return Answer("OK", "simple", value, vtype=(self.nodes.get(path) or {}).get("vtype", ""),
                      note=note and f"{note}: {_short(value)}")

    def write(self, path: str, value) -> Answer:
        node = self.nodes.get(path)
        if self.master and path in (STATE_NODE, CONFIG_NODE) and node is not None:
            a = self._state_write(value) if path == STATE_NODE else self._config_write(value)
            self.log("write", path, _brief(value) if path == CONFIG_NODE else value, a)
            return a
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

    # --- the master's state and configuration download (as I/O Engineering and io-config do it) ---------

    def _state_write(self, value) -> Answer:
        req = (value or {}).get("request") if isinstance(value, dict) else None
        new = (req or {}).get("newState")
        if new not in ESM:
            return Answer("INVALID_VALUE", note=f"newState must be one of {', '.join(ESM)}")
        with self.lock:
            old = self.state["currentState"]
            self.state = {"currentState": new, "requestedState": new}
            for pos in self.al:            # the devices follow, also one that was switched by itself
                self._device_to(pos, ESM[new])
            self._set_master_vars()
            restart = new == "op" and self.pending_config is not None
        if restart and self.on_restart:
            self.on_restart()            # the bus is rebuilt with the downloaded ENI after this answer
        from app.devices import steps
        way = [old] + [ESM_NAME[b] for _, b in steps(ESM[old], ESM[new])]
        if way[-1] != new:
            way.append(new)
        note = f"master {' -> '.join(way)}" + (" (rebuilding the bus with the downloaded ENI)" if restart else "")
        return self._json_answer(STATE_NODE, value, "writeType", note)

    def _device_to(self, pos: int, al: int):
        self.al[pos] = al
        if self.devices:
            self.devices.transition(pos, al)

    def _slave_state(self, pos: int) -> dict:
        name = ESM_NAME[self.al.get(pos, 8)]
        return {"response": {"currentState": name, "requestedState": name}}

    def _slave_state_write(self, pos: int, value, t) -> Answer:
        """device_access/slave_state: one device by itself, never above the master's state."""
        new = value["request"].get("newState")
        if new not in ESM:
            return Answer("INVALID_VALUE", note=f"newState must be one of {', '.join(ESM)}")
        with self.lock:
            master = self.state["currentState"]
            if ESM[new] > ESM[master]:
                return Answer("FAILED", note=f"position {pos}: Ecat: Invalid state (the master is only in {master})")
            old = ESM_NAME[self.al[pos]]
            self._device_to(pos, ESM[new])
            self._set_master_vars()
        return Answer("OK", "json", value, t, note=f"position {pos}: {old} -> {new}")

    def request_state(self, new: str, pos: int = None) -> Answer:
        """The page's buttons: the same writes as through the Data Layer, so they are in the access log too."""
        if pos is None:
            return self.write(STATE_NODE, {"request": {"newState": new}})
        return self.write(MASTER + "device_access/slave_state", {"request": {
            "addressType": "fixedphysical", "address": self.slaves[pos]["ethercatAddr"], "newState": new}})

    def _config_write(self, value) -> Answer:
        from app.eni import Bus
        req = (value or {}).get("request") if isinstance(value, dict) else None
        if not isinstance(req, dict) or not isinstance(req.get("eni"), list):
            return Answer("INVALID_VALUE", note='expected {"request": {"eni": [bytes], "ini": [bytes]}}')
        if self.state["currentState"] != "init":
            return Answer("FAILED", note=f"the master must be in Init to take a configuration (it is in {self.state['currentState']})")
        try:
            eni, ini = bytes(req["eni"]), bytes(req.get("ini") or [])
            bus = Bus.parse(eni, ini)
        except (ValueError, TypeError) as e:
            return Answer("INVALID_VALUE", note=f"not an ENI: {e}")
        except Exception as e:                # XML errors
            return Answer("INVALID_VALUE", note=f"not an ENI: {e}")
        err = self.on_download(eni, ini) if self.on_download else ""
        if err:
            return Answer("FAILED", note=f"ENI not saved: {err}")
        m = Master(bus)
        with self.lock:
            self.pending_config = (eni, ini)
            self.generated[CONFIG_NODE] = {"response": {"ini": list(ini), "eni": list(eni)}}
            self.generated[MASTER + "admin/fieldbus_config/checksum"] = {"response": {"checksums": m.checksums()}}
        return self._json_answer(CONFIG_NODE, value, "writeType",
                                 f"ENI with {len(bus.devices)} devices saved; applied when the master goes to Op")

    def _set_valid(self):
        v = self.areas.get("from_devices", {}).get("vars", {}).get(machine.VALID)
        if v:
            on = min(self.al.values(), default=1) >= 4 if self.hybrid is not None else ESM[self.state["currentState"]] >= 4
            shm.put(self.images["from_devices"], v, on)

    def device_state_by_line(self, pos: int, al: int) -> bool:
        """Hybrid mode: the real master took a simulated device to a state. False: its module failed."""
        with self.lock:
            self.al[pos] = al
            if self.devices:
                self.devices.transition(pos, al)
            self._set_valid()
            return not self.devices or self.devices.runs[pos].status != "failed"

    def _set_master_vars(self):
        self._set_valid()
        v = self.areas.get("input", {}).get("vars", {}) if hasattr(self, "areas") else {}
        for name in ("Master/States.Current", "Master/States.Requested"):
            if name in v:
                shm.put(self.images["input"], v[name], ESM[self.state["currentState"]])
        if self.master:                    # a device below SafeOp doesn't take part in the process data exchange
            valid = bool(self.al) and min(self.al.values()) >= 4 and ESM[self.state["currentState"]] >= 4
            for name in ("Master/SyncUnits/default.WkcValidIn", "Master/SyncUnits/default.WkcValidOut"):
                if name in v:
                    shm.put(self.images["input"], v[name], valid)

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
        pos = autoinc_pos(req.get("addressedRequest", req), self.slaves)
        if (sub in ("device_access/slave_online_info", "device_access/soe/parameter", "device_access/slave_state") or sub.startswith("device_access/coe/")
                or sub in BUS_CALLS or any(k[0] == sub for k in self.rec.calls)):
            if pos is None or pos not in self.slaves:
                return Answer("FAILED", note="no device at this address (Ecat: Device not found)")
        t = self.rec.ref(path, "readType")
        if sub == "device_access/slave_state":
            r = self._slave_state(pos)
            return Answer("OK", "json", r, t, note=f"position {pos}: {r['response']['currentState']}")
        if pos is not None and sub.startswith(MAILBOX) and self.al.get(pos) == 1:
            return Answer("FAILED", note=f"position {pos}: {NO_MAILBOX}")
        if self.master and sub in BUS_CALLS and BUS_CALLS[sub][1] == "read":
            d = self.master.bus.devices[pos]
            r = BUS_CALLS[sub][0](self.master, d, req)
            if sub == "device_access/slave_online_info":
                r["alStatus"] = self.al[pos]
            return Answer("OK", "json", {"response": r}, t, note=f"position {pos}: from the ENI")
        if sub == "device_access/soe/parameter" and self.devices:
            a = self._module_answer(pos, "SoE", "read", req, t)
            if a is not None:
                return a
        if sub in COE_NODES and self.devices:
            a = self._module_answer(pos, "CoE", "read", req, t, node=sub.rsplit("/", 1)[1])
            if a is not None:
                return a
            if self.master and pos is not None and "CoE" not in self.master.bus.devices[pos].protocols:
                return Answer("FAILED", note=self._no_coe(pos))
        if pos is None:
            return None                  # addresses no device (e.g. slave_address_mapping): the node's own answer
        if self.master and pos not in self.rec_pos:
            return Answer("FAILED", note=self._no_coe(pos) if sub in COE_NODES else f"position {pos}: {sub} not simulated for this device yet")
        rpos = self.rec_pos.get(pos, pos)
        c = self._call(sub, rpos, req, "read")
        if c is not None and sub != "device_access/slave_online_info":
            return self._call_answer(c, pos, t)
        if sub == "device_access/slave_online_info":
            return Answer("OK", "json", {"response": dict(self.rec.slaves[rpos], alStatus=self.al.get(pos, 8))}, t, note=f"online info of position {pos}")
        if sub == "device_access/soe/parameter":
            idn, flags = req.get("idn"), req.get("elementFlags")
            p = self.rec.soe.get((rpos, idn))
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
                e = self.rec.soe_elements.get((rpos, idn, flags))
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
            r = self.rec.coe_lists.get((rpos, req.get("listType")))
            return Answer("OK", "json", {"response": r}, t, note=f"CoE list {req.get('listType')}") if r is not None \
                else Answer("FAILED", note="not recorded")
        if sub == "device_access/coe/object_description":
            r = self.rec.coe_objects.get((rpos, req.get("objectIndex")))
            return Answer("OK", "json", {"response": r}, t, note=f"CoE {req.get('objectIndex', 0):#06x}") \
                if r is not None else Answer("FAILED", note="not recorded")
        if sub in ("device_access/coe/entry_description", "device_access/coe/sdo"):
            key = (pos, req.get("objectIndex"), req.get("subIndex"))
            e = self.rec.coe_entries.get((rpos,) + key[1:])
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

    def _no_coe(self, pos):
        d = self.master.bus.devices[pos] if self.master else None
        if d and "CoE" in d.protocols:
            return f"position {pos}: Ecat CoE: Protocol not supported (no object dictionary: upload the device's ESI on the page)"
        return f"position {pos}: Ecat CoE: Protocol not supported (the ENI gives the device no CoE)"

    def _module_answer(self, pos, protocol, op, req, t, value=None, node=""):
        """A device module's answer as an Answer, or None when no module handles it."""
        if pos is None:
            return None
        with self.lock:
            r = self.devices.mailbox(pos, protocol, op, {k: v for k, v in req.items()
                                                         if k not in ("addressType", "address")}, node)
        if r is None:
            return None
        what = f"{idn_text(req.get('idn'))} {req.get('elementFlags', '')}".strip() if protocol == "SoE" else _coe_text(node, req)
        if "error" in r:
            return Answer("FAILED", note=f"{what}: {r['error']} (module)")
        if op == "write":
            data = bytes(req.get("data") or [])
            if protocol == "SoE":
                with self.lock:
                    self.soe_written[(pos, req.get("idn"))] = data      # for the report
            return Answer("OK", "json", value, t, note=f"{what} := {data.hex(' ').upper()} (module)")
        data = (r.get("response") or {}).get("data")
        shown = bytes(data).hex(" ").upper() if isinstance(data, list) else _short(r.get("response"), 120)
        return Answer("OK", "json", {"response": r.get("response")}, t, note=f"{what}: {shown} (module)")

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
        pos = autoinc_pos(req.get("addressedRequest", req), self.slaves)
        t = self.rec.ref(path, "writeType") or self.rec.ref(path, "readType")
        if sub == "device_access/slave_state" or sub.startswith(MAILBOX):
            if pos is None or pos not in self.slaves:
                return Answer("FAILED", note="no device at this address (Ecat: Device not found)")
            if sub == "device_access/slave_state":
                return self._slave_state_write(pos, value, t)
            if self.al.get(pos) == 1:
                return Answer("FAILED", note=f"position {pos}: {NO_MAILBOX}")
        if self.master and sub in BUS_CALLS and BUS_CALLS[sub][1] == "write":
            if pos is None or pos not in self.slaves:
                return Answer("FAILED", note="no device at this address (Ecat: Device not found)")
            d = self.master.bus.devices[pos]
            return Answer("OK", "json", {"response": BUS_CALLS[sub][0](self.master, d, req)},
                          self.rec.ref(path, "readType") or t, note=f"position {pos}: from the ENI")
        rpos = self.rec_pos.get(pos, pos)
        c = self._call(sub, rpos, req, "write")       # methods the master serves on write (slave_variables/config_info)
        if c is not None:
            return self._call_answer(c, pos, self.rec.ref(path, "readType") or t)
        if sub == "device_access/soe/parameter" and self.devices:
            a = self._module_answer(pos, "SoE", "write", req, t, value)
            if a is not None:
                return a
        if sub == "device_access/coe/sdo" and self.devices:
            a = self._module_answer(pos, "CoE", "write", req, t, value, "sdo")
            if a is not None:
                return a
        if sub == "device_access/soe/parameter":
            idn = req.get("idn")
            if (rpos, idn) not in self.rec.soe:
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
            if (rpos,) + key[1:] not in self.rec.coe_entries:
                return Answer("FAILED", note="not recorded" if pos in self.rec_pos or not self.master else self._no_coe(pos))
            with self.lock:
                self.sdo_written[key] = bytes(req.get("data") or [])
            return Answer("OK", "json", value, t, note=f"CoE {key[1]:#06x}:{key[2]} := {bytes(req.get('data') or []).hex(' ').upper()}")
        return None

    # --- process images -------------------------------------------------------------------------------

    def _areas(self) -> dict:
        if self.master:
            out = {}
            for k in ("input", "output"):
                m = self.master.memory_map(k)
                out[k] = {"base": RT + k, "size": self.master.in_size if k == "input" else self.master.out_size,
                          "type": shm.INPUT if k == "input" else shm.OUTPUT,
                          "vars": {v["name"]: v for v in m["variables"]}, "revision": m["revision"], "map_json": m}
            return out
        out = {}
        for k in ("input", "output"):
            info = (self.rec.nodes.get(RT + k + "/info") or {}).get("json_value")
            m = (self.rec.nodes.get(RT + k + "/map") or {})
            if not info or not m.get("fbs"):
                continue
            out[k] = {"base": RT + k, "size": info["sizeBytes"], "type": shm.INPUT if info["type"] == "Input" else shm.OUTPUT,
                      "vars": {v["name"]: v for v in m["json_value"]["variables"]},
                      "revision": m["json_value"].get("revision", 0), "map_fbs": m["fbs"]}
        return out

    def _rt_var(self, path):
        for k, a in self.areas.items():
            prefix = a["base"] + "/data/"
            if path.startswith(prefix) and path[len(prefix):] in a["vars"]:
                return k, a["vars"][path[len(prefix):]]
        return None

    def _seed_images(self):
        """Start values: what the real master's process data nodes showed when recorded (same name and size);
        with a bus, the master's own variables from the ENI/ini and the master in OP."""
        for k, a in self.areas.items():
            for name, v in a["vars"].items():
                node = self.rec.nodes.get(RT + k + "/data/" + name)
                if node and node.get("read_result") == "OK" and node.get("json") is not None:
                    try:
                        shm.put(self.images[k], v, node["json"])
                    except (ValueError, TypeError, KeyError):
                        pass
        if self.master and "input" in self.areas:
            dc = self.master.dc_master_config()
            seed = {"Master/States.Current": 8, "Master/States.Requested": 8,
                    "Master/Task.CycleTime": self.master.bus.cycle_us * 1000,
                    "Master/DistributedClocks.OutputShiftTime": dc["outputShiftTime"],
                    "Master/DistributedClocks.SendOffset": dc["sendOffset"],
                    "Master/SyncUnits/default.WkcValidIn": True, "Master/SyncUnits/default.WkcValidOut": True}
            for name, value in seed.items():
                v = self.areas["input"]["vars"].get(name)
                if v:
                    shm.put(self.images["input"], v, value)

    def image(self, area: str) -> bytes:
        with self.lock:
            return bytes(self.images[area])

    def set_image(self, area: str, data: bytes):
        with self.lock:
            self.images[area][:] = data

    def set_input(self, name: str, value) -> Answer:
        """The page sets a device's input. An input wired to a terminal is set there (the module copies it to the
        bus every cycle); one the module doesn't offer as a terminal is set in the process image."""
        area = "to_devices" if name in self.areas.get("to_devices", {}).get("vars", {}) else "input"
        return self.write(self.areas[area]["base"] + "/data/" + name, value)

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
                 "unit": (v.get("metadata") or {}).get("unit", ""), "value": shm.get(img, v)} for n, v in sorted(self.areas[area]["vars"].items(),
                                                              key=lambda x: x[1]["bitoffset"])]


# device calls the core answers from the bus: sub-path -> (Master method, request method)
BUS_CALLS = {
    "device_access/slave_config_info": (lambda m, d, req: m.slave_config_info(d), "read"),
    "device_access/slave_online_info": (lambda m, d, req: m.slave_online_info(d), "read"),
    "device_access/distributed_clock/config_info": (lambda m, d, req: m.dc_config(d), "read"),
    "device_access/distributed_clock/online_info": (lambda m, d, req: m.dc_online(d), "read"),
    "device_access/slave_status": (lambda m, d, req: {"status": 0}, "read"),
    "device_access/slave_variables/config_info": (lambda m, d, req: m.slave_variables(d, req.get("varType")), "write"),
}


def _brief(value):
    """A configuration write for the log without the whole file."""
    req = (value or {}).get("request") if isinstance(value, dict) else None
    if isinstance(req, dict):
        return {"request": {k: f"({len(v)} bytes)" if isinstance(v, list) else v for k, v in req.items()}}
    return value


def idn_text(idn) -> str:
    if not isinstance(idn, int):
        return str(idn)
    return f"{'P' if idn & 0x8000 else 'S'}-{(idn >> 12) & 7}-{idn & 0xFFF:04d}"
