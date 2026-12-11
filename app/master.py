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
