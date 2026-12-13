# SPDX-License-Identifier: MIT

"""The EEPROM (SII, ETG.1000.6) of a simulated device, made from what the ENI says about it: the master checks vendor,
product and revision in it, and a bus scan reads names, sync managers and PDOs."""

import struct

from app.eni import MBX_BITS

# ENI data type -> CoE data type number (ETG.1000.6)
TYPES = {"BOOL": 0x01, "BIT": 0x01, "SINT": 0x02, "INT": 0x03, "DINT": 0x04, "USINT": 0x05, "UINT": 0x06, "UDINT": 0x07, "REAL": 0x08, "LREAL": 0x11,
         "LINT": 0x15, "ULINT": 0x1B, "BYTE": 0x05, "WORD": 0x06, "DWORD": 0x07}
STRINGS, GENERAL, FMMU, SYNCM, TXPDO, RXPDO = 10, 30, 40, 41, 50, 51


def crc8(data: bytes) -> int:
    c = 0xFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c << 1 ^ 0x07) & 0xFF if c & 0x80 else c << 1
    return c


def build(d, sms: dict) -> bytes:
    """d: app/eni.py Device; sms: number -> (start, length, control, ...) of its sync managers (app/line.py)."""
    strings = []

    def text(s) -> int:
        s = (s or "").encode("latin-1", "replace")[:80]
        if not s:
            return 0
        if s not in strings:
            if len(strings) >= 255:
                return 0
            strings.append(s)
        return strings.index(s) + 1

    ident = d.identity
    head = bytearray(0x80)
    struct.pack_into("<H", head, 0, 0x0005)
    head[14] = crc8(head[:14])
    struct.pack_into("<IIII", head, 0x10, ident["vendorId"], ident["productCode"], ident["revisionNumber"], ident["serialNumber"])
    if 0 in sms and 1 in sms and d.mbx_bits:
        box = sms[0][:2] + sms[1][:2]
        struct.pack_into("<4H", head, 0x28, *box)            # bootstrap
        struct.pack_into("<4H", head, 0x30, *box)            # standard
    struct.pack_into("<H", head, 0x38, d.mbx_bits)
    struct.pack_into("<HH", head, 0x7C, 15, 1)               # 16 kbit

    name = text(d.name)
    general = bytearray(32)
    general[2] = general[3] = name
    if "CoE" in d.protocols:
        general[5] = 0x01 | 0x02 | 0x20                      # SDO, SDO information, complete access
    general[6], general[7], general[8] = "FoE" in d.protocols, "EoE" in d.protocols, "SoE" in d.protocols
    struct.pack_into("<H", general, 16, 0x0011)              # both ports
    cats = [(GENERAL, bytes(general))]
    fmmu = ([1] if any(p.direction == "Rx" for p in d.pdos) else []) + ([2] if any(p.direction == "Tx" for p in d.pdos) else []) + ([3] if d.mbx_bits else [])
    if fmmu:
        cats.append((FMMU, bytes(fmmu)))
    if sms:
        rows = b""
        for i in range(max(sms) + 1):
            start, length, control = sms.get(i, (0, 0, 0))[:3]
            mailbox, out = control & 3 == 2, control & 0x0C == 4
            rows += struct.pack("<HHBBBB", start, length, control, 0, 1 if length else 0, 0 if not length else (1 if out else 2) if mailbox else (3 if out else 4))
        cats.append((SYNCM, rows))
    for cat, direction in ((TXPDO, "Tx"), (RXPDO, "Rx")):
        body = b""
        for p in [p for p in d.pdos if p.direction == direction]:
            body += struct.pack("<HBBBBH", p.index, len(p.entries), p.sm & 0xFF, 0, text(p.name), 0)
            for e in p.entries:
                body += struct.pack("<HBBBBH", e.index, e.sub & 0xFF, text(e.name), TYPES.get(e.data_type, 0) if e.index else 0, e.bitlen & 0xFF, 0)
        if body:
            cats.append((cat, body))
    table = bytes([len(strings)]) + b"".join(bytes([len(s)]) + s for s in strings)
    out = bytes(head)
    for cat, body in [(STRINGS, table)] + cats:
        body += b"\0" * (len(body) % 2)
        out += struct.pack("<HH", cat, len(body) // 2) + body
    return out + b"\xff\xff"
