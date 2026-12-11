#!/usr/bin/env python3
"""Convert a ctrlX DRIVE parameter file (.par, "SERCOS-ASCII", saved by ctrlX DRIVE Engineering or the drives app)
into SoE records (format: app/recording.py) - the drive's parameter set for the simulator, without reading the
drive over the bus.

    tools/par_to_soe.py <file.par> <pos> <out.txt>

Each block of the file: IDN, name, attribute (32 bits as text, bit 31 first), unit, minimum, maximum, value lines.
The SoE bytes follow the attribute (SERCOS):
  bits 16-18 data length: 1 = 2 bytes, 2 = 4, 3 = 8; 4/5/6/7 = variable list of 1/2/4/8-byte elements
             (list = 2 bytes actual length + 2 bytes maximum length, in bytes, then the elements)
  bit 19     procedure command
  bits 20-22 display format: 0 binary, 1 unsigned, 2 signed, 3 hex, 4 text, 5 IDN, 6 float
  bits 24-27 decimal places
Output: one {"kind": "soe", "pos", "idn", "attribute", "value", "name", "unit", "min", "max"} per line
(bytes as lists of ints; name/unit as the SoE element bytes; "error" names a value the converter could not read).
"""

import json
import re
import struct
import sys

LENGTH = {1: 2, 2: 4, 3: 8}
LIST_ELEM = {4: 1, 5: 2, 6: 4, 7: 8}


def idn_number(text: str) -> int:
    """'S-0-0017' -> 17, 'P-0-0115' -> 0x8073, 'S-0-1050.0.8' -> SI/SE in the high 16 bits."""
    m = re.fullmatch(r"([SP])-(\d)-(\d{4})(?:\.(\d+)\.(\d+))?", text.strip())
    if not m:
        raise ValueError(f"not an IDN: {text!r}")
    n = (0x8000 if m[1] == "P" else 0) | (int(m[2]) << 12) | int(m[3])
    if m[4] is not None:
        n |= (int(m[4]) << 24) | (int(m[5]) << 16)
    return n


def element_bytes(text: str, size: int, fmt: int, decimals: int) -> bytes:
    t = text.strip()
    if fmt == 6:                                   # float
        return struct.pack("<f" if size == 4 else "<d", float(t))
    if fmt == 5:                                   # IDN
        return idn_number(t).to_bytes(size, "little")
    if fmt == 0:                                   # binary 0000.0000...
        v = int(t.replace(".", ""), 2)
    elif t.lower().startswith("0x"):
        v = int(t, 16)
    else:
        if decimals:
            v = round(float(t) * 10 ** decimals)
        else:
            v = int(t) if re.fullmatch(r"-?\d+", t) else round(float(t))
    if v < 0:
        v += 1 << (8 * size)
    return v.to_bytes(size, "little")


def text_element(text: str) -> bytes:
    """A text element (name, unit) as SoE sends it: 2 bytes actual length, 2 bytes maximum, then the characters."""
    b = text.encode("latin-1")
    return len(b).to_bytes(2, "little") + len(b).to_bytes(2, "little") + b


def value_bytes(attr: int, lines: list) -> bytes:
    length = (attr >> 16) & 7
    fmt = (attr >> 20) & 7
    decimals = (attr >> 24) & 15
    if length in LENGTH:
        return element_bytes(lines[0], LENGTH[length], fmt, decimals)
    if fmt == 4:                                   # text: one line "<actual> <maximum> <characters>"
        head = lines[0].split(" ", 2)
        actual, maximum = int(head[0]), int(head[1])
        data = (head[2] if len(head) > 2 else "").encode("latin-1")[:actual]
        data += b"\0" * (actual - len(data))
        return actual.to_bytes(2, "little") + maximum.to_bytes(2, "little") + data
    actual, maximum = int(lines[0]), int(lines[1])
    data = b"".join(element_bytes(x, LIST_ELEM[length], fmt, decimals) for x in lines[2:] if x.strip() != "")
    if len(data) != actual:
        raise ValueError(f"list length {len(data)} != {actual}")
    return actual.to_bytes(2, "little") + maximum.to_bytes(2, "little") + data


def blocks(path: str):
    with open(path, encoding="latin-1") as f:
        lines = [x.rstrip("\r\n") for x in f]
    block = []
    for x in lines:
        if x == "|":
            yield block
            block = []
        else:
            block.append(x)
    if block:
        yield block


def convert(path: str, pos: int):
    out = []
    for i, b in enumerate(blocks(path)):
        if i == 0:                                 # header: format, date, name, type plate, address
            continue
        if len(b) < 6:
            continue
        idn_text, name, attr_text, unit, lo, hi = b[:6]
        rest = b[6:]
        attr = int(attr_text, 2)
        r = {"kind": "soe", "pos": pos, "idn": idn_number(idn_text), "attribute": list(attr.to_bytes(4, "little")),
             "name": list(text_element(name)), "unit": None if unit == "--" else list(text_element(unit))}
        length, fmt, dec = (attr >> 16) & 7, (attr >> 20) & 7, (attr >> 24) & 15
        for key, t in (("min", lo), ("max", hi)):
            r[key] = None
            if t != "--" and length in LENGTH:
                try:
                    r[key] = list(element_bytes(t, LENGTH[length], fmt, dec))
                except ValueError:
                    pass
        try:
            r["value"] = None if not rest or rest == ["--"] else list(value_bytes(attr, rest))
        except (ValueError, IndexError, KeyError, OverflowError) as e:
            r["value"] = None
            r["error"] = f"{idn_text}: {e}"
        out.append(r)
    return out


if __name__ == "__main__":
    recs = convert(sys.argv[1], int(sys.argv[2]))
    with open(sys.argv[3], "w", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")
    bad = [r for r in recs if "error" in r]
    print(f"{len(recs)} parameters, {len(bad)} values not converted")
    for r in bad[:20]:
        print("  ", r["error"])
