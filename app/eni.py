# SPDX-License-Identifier: MIT

"""The bus as an ENI (EtherCAT Network Information, ETG.2100) describes it - what the core builds the master from.

    bus = Bus.parse(eni_bytes, ini_bytes)
    bus.devices[i]: name, phys_addr, auto_inc, identity, mailbox protocols and sizes, DC, previous device/port,
                    process data ranges (BitStart/BitLength), PDOs with their entries, InitCmds
    bus.inputs / bus.outputs: process image variables (Name, DataType, BitSize, BitOffs) and byte sizes
    bus.cycle_us: from the ini (CycleTimeUs) or the ENI's Cyclic/CycleTime
"""

import re
import xml.etree.ElementTree as ET

# ENI DataType -> Data Layer type and ETG base type (ETG.1000.6 / ETG.2000), as the ctrlX master reports them
DATA_TYPES = {
    "BOOL": ("types/plc/bool", 1), "BIT": ("types/plc/bit", 1), "SINT": ("types/plc/sint", 2),
    "INT": ("types/plc/int", 3), "DINT": ("types/plc/dint", 4), "USINT": ("types/plc/usint", 5),
    "UINT": ("types/plc/uint", 6), "UDINT": ("types/plc/udint", 7), "REAL": ("types/plc/real", 8),
    "LREAL": ("types/plc/lreal", 17), "LINT": ("types/plc/lint", 21), "ULINT": ("types/plc/ulint", 27),
    "BYTE": ("types/plc/byte", 30), "WORD": ("types/plc/word", 31), "DWORD": ("types/plc/dword", 32),
    "LWORD": ("types/plc/lword", 33),
}

# mailbox protocol bits (ESC register 0x0E / slave_config_info mbxProtocols)
MBX_BITS = {"AoE": 0x01, "EoE": 0x02, "CoE": 0x04, "FoE": 0x08, "SoE": 0x10, "VoE": 0x20}


def num(text, default=0) -> int:
    """ENI numbers: decimal, '#x1A00' or '0x1A00'."""
    if text is None:
        return default
    t = text.strip()
    if t.startswith("#x") or t.lower().startswith("0x"):
        return int(t[2:], 16)
    try:
        return int(t)
    except ValueError:
        return default


def _text(el, path, default=None):
    x = el.find(path)
    return x.text if x is not None and x.text is not None else default


class Entry:
    def __init__(self, index, sub, bitlen, name, data_type):
        self.index, self.sub, self.bitlen, self.name, self.data_type = index, sub, bitlen, name, data_type


class Pdo:
    def __init__(self, el, direction):
        self.direction = direction                    # "Rx" (outputs) or "Tx" (inputs)
        self.index = num(_text(el, "Index"))
        self.name = _text(el, "Name", "")
        self.sm = num(el.get("Sm"), -1)
        self.entries = [Entry(num(_text(e, "Index")), num(_text(e, "SubIndex")), num(_text(e, "BitLen")),
                              _text(e, "Name", ""), _text(e, "DataType", "")) for e in el.findall("Entry")]


class Device:
    def __init__(self, el, position):
        info = el.find("Info")
        self.position = position
        self.name = _text(info, "Name", "")
        self.phys_addr = num(_text(info, "PhysAddr"))
        self.auto_inc = num(_text(info, "AutoIncAddr")) & 0xFFFF
        self.identity = {"vendorId": num(_text(info, "VendorId")), "productCode": num(_text(info, "ProductCode")),
                         "revisionNumber": num(_text(info, "RevisionNo")), "serialNumber": num(_text(info, "SerialNo"))}
        self.physics = _text(info, "Physics", "")
        pd = el.find("ProcessData")
        self.pd_out = self.pd_in = None                # (BitStart, BitLength) in the process image
        self.pdos = []
        if pd is not None:
            if pd.find("Send") is not None:
                self.pd_out = (num(_text(pd, "Send/BitStart")), num(_text(pd, "Send/BitLength")))
            if pd.find("Recv") is not None:
                self.pd_in = (num(_text(pd, "Recv/BitStart")), num(_text(pd, "Recv/BitLength")))
            # only PDOs assigned to a sync manager are in the process image
            self.pdos = [Pdo(p, "Rx") for p in pd.findall("RxPdo") if p.get("Sm") is not None] + \
                        [Pdo(p, "Tx") for p in pd.findall("TxPdo") if p.get("Sm") is not None]
        mb = el.find("Mailbox")
        self.protocols = []
        self.mbx_out = self.mbx_in = self.boot_out = self.boot_in = 0
        if mb is not None:
            self.protocols = [p.text.strip() for p in mb.findall("Protocol") if p.text and p.text.strip() in MBX_BITS]
            self.mbx_out, self.mbx_in = num(_text(mb, "Send/Length")), num(_text(mb, "Recv/Length"))
            self.boot_out = num(_text(mb, "BootStrap/Send/Length"), self.mbx_out)
            self.boot_in = num(_text(mb, "BootStrap/Recv/Length"), self.mbx_in)
        dc = el.find("DC")
        self.dc = dc is not None
        self.dc_ref = bool(dc is not None and dc.find("ReferenceClock") is not None
                           and (dc.find("ReferenceClock").text or "1").strip() not in ("0", "false"))
        self.dc_cycle0 = num(_text(dc, "CycleTime0")) if dc is not None else 0
        self.dc_cycle1 = num(_text(dc, "CycleTime1")) if dc is not None else 0
        self.dc_shift = num(_text(dc, "ShiftTime")) if dc is not None else 0
        prev = el.find("PreviousPort")
        self.prev_addr = num(_text(prev, "PhysAddr")) if prev is not None else 0
        port = (_text(prev, "Port", "") or "").strip() if prev is not None else ""
        self.prev_port = "ABCD".index(port) if port in ("A", "B", "C", "D") else num(port, 255) if port else 255
        # the device's startup parameters (CoE SDO / SoE IDN writes per transition), for its module
        self.coe_init = mb.find("CoE/InitCmds") if mb is not None else None
        self.soe_init = mb.find("SoE/InitCmds") if mb is not None else None
        self.xml = el

    @property
    def mbx_bits(self) -> int:
        b = 0
        for p in self.protocols:
            b |= MBX_BITS[p]
        return b


class Variable:
    def __init__(self, el):
        self.name = _text(el, "Name", "")
        self.data_type = _text(el, "DataType", "")
        self.bitsize = num(_text(el, "BitSize"))
        self.bitoffs = num(_text(el, "BitOffs"))

    @property
    def type(self) -> str:
        return DATA_TYPES.get(self.data_type, ("types/plc/byte", 0))[0]


def parse_ini(data: bytes) -> dict:
    """The keys of the master's ini file: [EtherCAT.Master] as they are, other sections as "<Sub>.<key>"
    ("DC.SyncShiftTimeNs")."""
    out, section = {}, ""
    for line in (data or b"").decode("utf-8", "replace").splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]")
        elif "=" in line and section.startswith("EtherCAT.Master"):
            k, v = line.split("=", 1)
            sub = section[len("EtherCAT.Master."):]
            out[(sub + "." if sub else "") + k.strip()] = v.strip()
    return out


class Bus:
    def __init__(self, root, eni_bytes: bytes, ini_bytes: bytes = b""):
        self.eni_bytes, self.ini_bytes = eni_bytes, ini_bytes
        cfg = root.find("Config") if root.tag != "Config" else root
        self.master_name = _text(cfg, "Master/Info/Name", "ethercatmaster")
        self.devices = [Device(s, i) for i, s in enumerate(cfg.findall("Slave"))]
        pi = cfg.find("ProcessImage")
        self.inputs = [Variable(v) for v in pi.findall("Inputs/Variable")] if pi is not None else []
        self.outputs = [Variable(v) for v in pi.findall("Outputs/Variable")] if pi is not None else []
        self.in_bytes = num(_text(pi, "Inputs/ByteSize")) if pi is not None else 0
        self.out_bytes = num(_text(pi, "Outputs/ByteSize")) if pi is not None else 0
        self.ini = parse_ini(ini_bytes)
        cyc = _text(cfg, "Cyclic/CycleTime")
        self.cycle_us = num(self.ini.get("CycleTimeUs")) if self.ini.get("CycleTimeUs") else (num(cyc) if cyc else 4000)

    @classmethod
    def parse(cls, eni_bytes: bytes, ini_bytes: bytes = b"") -> "Bus":
        root = ET.fromstring(eni_bytes)
        return cls(root, eni_bytes, ini_bytes)

    def device_by_addr(self, addr: int):
        return next((d for d in self.devices if d.phys_addr == addr), None)

    def device_vars(self, device, direction: str) -> list:
        """The process image variables of one device ("in" or "out"), in image order."""
        vs = self.inputs if direction == "in" else self.outputs
        return [v for v in vs if v.name.split("/", 1)[0] == device.name]
