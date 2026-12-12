# SPDX-License-Identifier: MIT

"""The EtherCAT master's answers, built from the bus (app/eni.py) - so any bus can be simulated, not only a
recorded one. Rules derived from two recordings of the ctrlX EtherCAT master on the X3 at .22
(recordings/x3-22-1210: 3 devices, x3-22-1211b: XCS2 only); tests/test_master.py compares against both.

Realtime areas:
  input  = ENI input bytes rounded up to 16, then a 144-byte master block (Master/... variables at fixed offsets,
           the working counter state bits at +1026 bits (in) / +1028 bits (out))
  output = ENI output bytes rounded up to 16
  map    = all variables sorted by name; device variables with the master's description text and references
"""

import zlib

from app.eni import DATA_TYPES, Bus

RT = "fieldbuses/ethercat/master/instances/ethercatmaster/realtime_data/"
NONE32, NONE16 = 4294967295, 65535
MASTER_BLOCK = 144                     # bytes after the ENI inputs
WKC_IN, WKC_OUT = 1026, 1028           # bit offsets in the master block (wkcValidOffset); WkcValid bits are +1

# name -> (bit offset in the master block, bit size, type, unit, description), as the real master publishes them
MASTER_VARS = {
    "Master/States.Current": (0, 32, "types/plc/udint", "", "EtherCAT master: Current state"),
    "Master/States.Requested": (32, 32, "types/plc/udint", "", "EtherCAT master: Requested state"),
    "Master/DistributedClocks.SyncMode": (288, 32, "types/plc/udint", "", "EtherCAT master: Synchronization mode"),
    "Master/Task.CycleTime": (320, 32, "types/plc/udint", "ns", "Task: Cycle time"),
    "Master/Task.StartTime": (352, 64, "types/plc/ulint", "ns", "Task: Start time"),
    "Master/DistributedClocks.OutputShiftTime": (480, 32, "types/plc/udint", "ns",
                                                 "Time distance between task start time and DC_BASE"),
    "Master/DistributedClocks.SendOffset": (544, 32, "types/plc/udint", "ns",
                                            "Send offset used for compensation of send jitter"),
    "Master/SyncUnits/default.WkcValidIn": (WKC_IN + 1, 1, "types/plc/bit", "", "Sync unit default: WkcValid for inputs"),
    "Master/SyncUnits/default.WkcValidOut": (WKC_OUT + 1, 1, "types/plc/bit", "", "Sync unit default: WkcValid for outputs"),
}


def align16(n: int) -> int:
    return (n + 15) // 16 * 16


def idn_text(idn: int) -> str:
    return f"{'P' if idn & 0x8000 else 'S'}-{(idn >> 12) & 7}-{idn & 0xFFF:04d}"


def checksum(data: bytes) -> list:
    """The master's eniCrc32 / iniCrc32: CRC-32 without the final XOR, little-endian bytes."""
    return list(((zlib.crc32(data) ^ 0xFFFFFFFF) & 0xFFFFFFFF).to_bytes(4, "little"))


SYNC_MODES = {"DCM_AUTO": "dcmAuto", "DCM_BUS_SHIFT": "dcmBusShift", "DCM_MASTER_SHIFT": "dcmMasterShift",
              "DCM_LINK_LAYER_REF_CLOCK": "dcmLinkLayerRefClock", "DCM_OFF": "dcmOff"}


def _empty_ranges():
    return [{"offset": NONE32, "size": 0} for _ in range(4)]


class Master:

    def __init__(self, bus: Bus):
        self.bus = bus
        self.in_size = align16(bus.in_bytes) + MASTER_BLOCK
        self.out_size = align16(bus.out_bytes)
        self.block_bits = align16(bus.in_bytes) * 8
        self._link = {}                         # variable name -> (device, pdo, entry)
        for d in bus.devices:
            for direction, pdo_dir in (("in", "Tx"), ("out", "Rx")):
                entries = [(p, e) for p in d.pdos if p.direction == pdo_dir for e in p.entries if e.index]
                for v, pe in zip(bus.device_vars(d, direction), entries):
                    self._link[v.name] = (d,) + pe

    # --- realtime areas ---------------------------------------------------------------------------------

    def master_var(self, name):
        off, size, typ, _unit, _ = MASTER_VARS[name]
        return {"name": name, "bitoffset": self.block_bits + off, "bitsize": size, "type": typ}

    def _description(self, v) -> str:
        link = self._link.get(v.name)
        if not link:
            return ""
        d, pdo, e = link
        if "SoE" in d.protocols and "CoE" not in d.protocols:
            return f"{d.name}  {pdo.name} ({idn_text(pdo.index)}): {idn_text(e.index)}"
        return f"{d.name}  {pdo.direction}PDO (0x{pdo.index:04X}): 0x{e.index:04X}:0x{e.sub:02X}"

    def memory_map(self, area: str) -> dict:
        """realtime_data/<area>/map as JSON (types/datalayer/memory_map)."""
        out = area == "output"
        rows = []
        for v in (self.bus.outputs if out else self.bus.inputs):
            rows.append({"name": v.name, "bitoffset": v.bitoffs, "bitsize": v.bitsize, "type": v.type,
                         "metadata": self._meta(self._description(v), "", write=out, device=True)})
        if not out:
            for name, (_off, _size, _typ, unit, desc) in MASTER_VARS.items():
                rows.append({**self.master_var(name), "metadata": self._meta(desc, unit, write=False, device=False)})
        rows.sort(key=lambda r: r["name"])
        return {"variables": rows, "revision": self.revision(), "disableInputImage": False}

    def _meta(self, desc, unit, write, device):
        wkc = "Master/SyncUnits/default.WkcValid" + ("Out" if write else "In")
        return {"nodeClass": "Variable",
                "operations": {"read": True, "write": write, "create": False, "delete": False, "browse": False},
                "description": desc, "descriptionUrl": "", "displayName": "", "displayFormat": "Auto", "unit": unit,
                "references": [{"type": "memberVariableNames", "targetAddress": ""},
                               {"type": "validRealtimeAddress", "targetAddress": RT + "input" if device else ""},   # input for outputs too (as the master)
                               {"type": "validRealtimeVariableNames",
                                "targetAddress": wkc if device else ""}]}

    def revision(self) -> int:
        """A number that changes when the layout changes (the real master's is a different hash)."""
        return zlib.crc32(self.bus.eni_bytes) & 0x7FFFFFFF

    # --- device calls -------------------------------------------------------------------------------------

    def address_mapping(self) -> dict:
        return {"AddressMappingEntryList": [{"address": {"addressType": "fixedphysical", "address": d.phys_addr},
                                             "slaveName": d.name} for d in self.bus.devices]}

    @staticmethod
    def port_descriptor(physics: str) -> int:
        """2 bits per port from the ENI Physics letters: Y (100BASE-TX) / H (MII) = 3, K (E-Bus) = 2."""
        code = {"Y": 3, "H": 3, "K": 2}
        return sum(code.get(c, 0) << (2 * i) for i, c in enumerate((physics or "")[:4]))

    def slave_config_info(self, d) -> dict:
        def ranges(pd):
            r = _empty_ranges()
            if pd and pd[1]:
                r[0] = {"offset": pd[0], "size": pd[1]}
            return r
        n_in, n_out = len(self.bus.device_vars(d, "in")), len(self.bus.device_vars(d, "out"))
        su = self.bus.devices[0].phys_addr if self.bus.devices else 0
        return {
            "autoIncAddr": d.auto_inc, "ethercatAddr": d.phys_addr, "identifyAdo": 0, "identifyValue": 0,
            "slaveHandle": d.position, "hcGroupIdx": 0, "previousEthercatAddr": d.prev_addr, "previousPort": d.prev_port,
            "slaveIdentity": dict(d.identity), "slaveName": d.name, "mbxProtocols": d.mbx_bits,
            "mbxStandard": {"sizeIn": d.mbx_in, "sizeOut": d.mbx_out},
            "mbxBootstrap": {"sizeIn": d.boot_in, "sizeOut": d.boot_out},
            "processDataIn": ranges(d.pd_in), "processDataOut": ranges(d.pd_out),
            "numProcessVarsIn": n_in, "numProcessVarsOut": n_out, "portDescriptor": self.port_descriptor(d.physics), "reserved01": [0, 0, 0],
            "wkcStateDiagOffsIn": [2 if d.pd_in else NONE16, NONE16, NONE16, NONE16],
            "wkcStateDiagOffsOut": [4 if d.pd_out else NONE16, NONE16, NONE16, NONE16], "reserved02": [0, 0, 0],
            "isPresent": True, "isHcGroupPresent": True, "dcSupport": d.dc, "isDisabled": False,
            "isDisconnected": False, "isExtended": False, "isRefClock": d.dc_ref, "isPotentialRefClock": False,
            "dcCycleTime0": d.dc_cycle0, "dcCycleTime1": d.dc_cycle1, "dcShiftTime": d.dc_shift,
            "masterSyncUnitIn": [su if d.pd_in else 0, 0, 0, 0],
            "masterSyncUnitOut": [su if d.pd_out else 0, 0, 0, 0]}

    def slave_variables(self, d, var_type: str) -> dict:
        direction = "in" if var_type == "input" else "out"
        wkc = self.block_bits + (WKC_IN if direction == "in" else WKC_OUT)
        rows = []
        for v in self.bus.device_vars(d, direction):
            link = self._link.get(v.name)
            if link and "SoE" in d.protocols and "CoE" not in d.protocols:
                proto = {"soe": {"configurationListIdn": link[1].index, "idn": link[2].index}}
            elif link:
                proto = {"coe": {"pdoIndex": link[1].index, "objectIndex": link[2].index, "subIndex": link[2].sub}}
            else:
                proto = {}
            rows.append({"variableInfo": {"name": v.name, "bitoffset": v.bitoffs, "bitsize": v.bitsize, "type": v.type},
                         "etgBaseType": DATA_TYPES.get(v.data_type, ("", 0))[1], "protocolInfo": proto,
                         "wkcStateDiagOffs": 2 if direction == "in" else 4, "wkcValidOffset": wkc})
        return {"slVarConfInfoResponseList": rows}

    def counts(self) -> dict:
        ds = self.bus.devices
        return {"num_configured_slaves": len(ds), "num_connected_slaves": len(ds),
                "num_configured_mailbox_slaves": sum(1 for d in ds if d.protocols),
                "num_connected_dc_slaves": sum(1 for d in ds if d.dc)}

    def _handle(self, d, port: int) -> int:
        """The handle of what is connected at a port: the previous device (port 0, 0x10000 = the master), or the
        device whose previous address/port is this device."""
        if port == 0:
            prev = self.bus.device_by_addr(d.prev_addr) if d.prev_addr else None
            return prev.position if prev else 0x10000
        nxt = next((x for x in self.bus.devices if x.prev_addr == d.phys_addr and x.prev_port == port), None)
        return nxt.position if nxt else NONE32

    def _delays(self, d):
        """(slaveDelay, propagationDelay) in ns, like the .22 bus: about 600 ns per hop each way."""
        behind = len(self.bus.devices) - 1 - d.position
        return 1180 * behind, 610 * d.position

    def slave_online_info(self, d, al_state: int = 8) -> dict:
        """What the master reads from the device. Physical values (ESC type, link and delay values) are those
        of a ctrlX device; the identity is the configured one."""
        ports = [self._handle(d, p) for p in range(4)]
        linked = sum(1 for h in ports if h != NONE32)
        return {
            "autoIncAddr": d.auto_inc, "ethercatAddr": d.phys_addr, "stationAlias": 0, "identifyValue": 0,
            "slaveHandle": d.position, "portSlaveHandles": ports, "slaveIdentity": dict(d.identity),
            "escType": 4, "escRevision": 3, "escBuild": 266, "escFeatures": 396,
            "portDescriptor": self.port_descriptor(d.physics), "reserved01": 0, "alStatus": al_state,
            "alStatusCode": 0, "mbxProtocols": d.mbx_bits, "dlStatus": 23091 if linked > 1 else 22035,
            "portState": 12339 if linked > 1 else 4625, "previousPort": d.prev_port, "systemTimeDifference": 0,
            "slaveDelay": self._delays(d)[0], "propagationDelay": self._delays(d)[1], "reserved02": [0, 0, 0, 0], "dcSupport": True,
            "dc64Support": True, "isRefClock": False, "lineCrossed": False, "lineCrossedFlags": 0,
            "cyclicWkcErrorCnt": 0, "slaveAbsentCnt": 0, "unexpectedAbsentCnt": 0, "isDeviceEmulation": False}

    def dc_config(self, d) -> dict:
        return {"dcSupport": d.dc, "dcReferenceClock": d.dc_ref, "CycleTime0": d.dc_cycle0,
                "CycleTime1": d.dc_cycle1, "ShiftTime": d.dc_shift}

    def dc_online(self, d) -> dict:
        slave_delay, prop = self._delays(d)
        return {"dcSupport": True, "dc64Support": True, "dcReferenceClock": False, "CycleTime0": d.dc_cycle0,
                "CycleTime1": d.dc_cycle1, "ShiftTime": d.dc_shift, "systemTimeDifference": 0,
                "slaveDelay": slave_delay, "propagationDelay": prop}

    def checksums(self) -> list:
        return [{"id": "eniCrc32", "checksum": checksum(self.bus.eni_bytes)},
                {"id": "iniCrc32", "checksum": checksum(self.bus.ini_bytes)}]

    def dc_master_config(self) -> dict:
        ini = self.bus.ini

        def n(key, default=0):
            try:
                return int(ini.get(key, default))
            except ValueError:
                return default
        shift = n("DC.SyncShiftTimeNs")
        return {"syncMode": SYNC_MODES.get(ini.get("SyncMode", "DCM_AUTO"), "dcmAuto"), "cycleTime": self.bus.cycle_us,
                "syncShiftTime": shift, "syncWindowMonitoring": False, "deviationLimit": 0,
                "continuousDelayCompensation": ini.get("DC.ContinuousDelayCompensation", "").upper() == "TRUE",
                "sendOffset": n("DC.SendOffsetNs"), "syncOffset": n("DC.SyncOffsetNs"),
                "outputShiftTime": shift, "inputShiftTime": n("DC.InputShiftTimeNs")}

    def master_nodes(self) -> dict:
        """Bus-dependent master nodes (path below the instance -> JSON value)."""
        c = self.counts()
        out = {f"admin/fieldbus_status/{k}": {"response": {"numSlaves": v}} for k, v in c.items()}
        out["admin/fieldbus_config/checksum"] = {"response": {"checksums": self.checksums()}}
        out["admin/fieldbus_config"] = {"response": {"ini": list(self.bus.ini_bytes), "eni": list(self.bus.eni_bytes)}}
        out["admin/distributed_clocks/config_info"] = {"response": self.dc_master_config()}
        out["device_access/slave_address_mapping"] = {"response": self.address_mapping()}
        return out

    # --- realtime data nodes (realtime_data/<area>/data/...) ------------------------------------------------

    def data_nodes(self) -> dict:
        """Path -> node (the recording's node form, with "meta_json" in place of the metadata bytes) for every
        variable and folder below realtime_data/<area>/data; the data node itself only gets its browse list."""
        out = {}
        for area in ("input", "output"):
            out.update(area_nodes(RT + area, self.memory_map(area)["variables"]))
        return out


def area_nodes(rt: str, rows: list, root=False) -> dict:
    """The nodes below <rt>/data for the rows of a memory map. The data node itself only gets its browse list (the
    recording has the rest), with root=True it is a complete node."""
    base = rt + "/data"

    def folder(path):
        return {"path": path, "browse": set(), "refs": {"rtNode": rt}, "ops": _ops(browse=True),
                "read_result": "INVALID_ADDRESS", "vtype": None,
                "meta_json": _node_meta("Folder", _ops(browse=True), "", "", [], rt)}
    out = {base: {"browse": set()}}
    if root:                                  # as the memory owners' data node: readable (all bytes) and browsable
        ops = _ops(read=True, browse=True)
        out[base] = dict(folder(base), ops=ops, read_result="OK", vtype="ARRAY_UINT8", meta_json=_node_meta(
            "Variable", ops, "Data of the memory node as byte array", "", [], rt))
    for row in rows:
        parts = row["name"].split("/")
        for i in range(len(parts) - 1):          # folders
            parent, path = "/".join([base] + parts[:i]), "/".join([base] + parts[:i + 1])
            out[parent].setdefault("browse", set()).add(parts[i])
            if path not in out:
                out[path] = folder(path)
        out["/".join([base] + parts[:-1])]["browse"].add(parts[-1])
        m = row["metadata"]
        path = base + "/" + row["name"]
        vtype = VTYPES.get(row["type"], "UINT8")
        if vtype == "UINT8" and row["bitsize"] > 8:
            vtype = "ARRAY_UINT8"                # ARRAY [..] OF BYTE
        out[path] = {"path": path, "browse": [], "refs": {"rtNode": rt}, "ops": m["operations"],
                     "read_result": "OK", "vtype": vtype, "json": 0,
                     "meta_json": _node_meta("Variable", m["operations"], m["description"], m["unit"],
                                             m["references"], rt)}
    for n in out.values():
        n["browse"] = sorted(n["browse"])
    return out


VTYPES = {"types/plc/bit": "BOOL8", "types/plc/bool": "BOOL8", "types/plc/byte": "UINT8", "types/plc/usint": "UINT8",
          "types/plc/sint": "INT8", "types/plc/word": "UINT16", "types/plc/uint": "UINT16", "types/plc/int": "INT16",
          "types/plc/dword": "UINT32", "types/plc/udint": "UINT32", "types/plc/dint": "INT32",
          "types/plc/lword": "UINT64", "types/plc/ulint": "UINT64", "types/plc/lint": "INT64",
          "types/plc/real": "FLOAT32", "types/plc/lreal": "FLOAT64"}


def _ops(read=False, write=False, browse=False):
    return {"read": read, "write": write, "create": False, "delete": False, "browse": browse}


def _node_meta(node_class, ops, description, unit, refs, rt_node):
    """A realtime data node's metadata as the master's nodes have it: the map row's references plus rtNode (sorted
    by type), the qos.lossless extension, no display name, the unit only when there is one."""
    m = {"nodeClass": node_class, "operations": ops, "description": description, "descriptionUrl": "",
         "displayFormat": "Auto", "extensions": [{"key": "qos.lossless", "value": "true"}],
         "references": sorted(list(refs) + [{"type": "rtNode", "targetAddress": rt_node}], key=lambda r: r["type"])}
    if unit:
        m["unit"] = unit
    return m
