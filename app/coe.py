# SPDX-License-Identifier: MIT

"""CoE parameter files: the object dictionary of one device, with its values, for a module's CoE (modules/sdk/coe.rs).

    d = from_esi(esi_bytes, identity, "file.xml")    the device of this identity in an ESI -> parameter file (a dict)
    add_startup(d, init_cmds)                        the ENI's startup writes as values in it
    dump(d) / load(bytes, identity)                  as JSON text to download, edit and upload again (checked)
    compact(d)                                       the form the module gets

The parameter file is meant to be read and edited by people: values are numbers, texts or hex bytes, not device bytes.
Every value order: ESI defaults (else 0 / empty), what the file says, and on top the ENI's startup writes, which the
module applies at each state change, as the real master sends them.
"""

import json
import re
import struct

from .eni import num
from .xmlsafe import XmlError, parse_xml

FORMAT = "ecat-sim-coe/1"

# ETG.1000.6 data type index of the ESI's type names
TYPES = {"BOOL": 0x01, "BIT": 0x01, "SINT": 0x02, "INT": 0x03, "DINT": 0x04, "USINT": 0x05, "UINT": 0x06, "UDINT": 0x07,
         "REAL": 0x08, "VISIBLE_STRING": 0x09, "OCTET_STRING": 0x0A, "UNICODE_STRING": 0x0B, "TIME_OF_DAY": 0x0C,
         "TIME_DIFFERENCE": 0x0D, "LREAL": 0x11, "LINT": 0x15, "ULINT": 0x1B, "GUID": 0x1D, "BYTE": 0x1E, "WORD": 0x1F,
         "DWORD": 0x20, "BITARR8": 0x2D, "BITARR16": 0x2E, "BITARR32": 0x2F}
TYPES.update({f"BIT{n}": 0x2F + n for n in range(1, 17)})
BITS = {"BOOL": 1, "BIT": 1, "SINT": 8, "INT": 16, "DINT": 32, "USINT": 8, "UINT": 16, "UDINT": 32, "REAL": 32, "LREAL": 64,
        "LINT": 64, "ULINT": 64, "BYTE": 8, "WORD": 16, "DWORD": 32, "GUID": 128, "BITARR8": 8, "BITARR16": 16,
        "BITARR32": 32, "TIME_OF_DAY": 48, "TIME_DIFFERENCE": 48, **{f"BIT{n}": n for n in range(1, 17)}}
SIGNED = {"SINT", "INT", "DINT", "LINT"}
HEX_TYPES = {"OCTET_STRING", "UNICODE_STRING", "GUID", "TIME_OF_DAY", "TIME_DIFFERENCE", "PADDING"}
OBJECT_CODES = {"var": 7, "array": 8, "record": 9}
STATES = ("preop", "safeop", "op")
MAX_BITS = 8 * 65536


class CoeError(ValueError):
    pass


# --- values ---------------------------------------------------------------------------------------------------------

def encode(value, typ: str, bits: int) -> bytes:
    """A value of the parameter file as device bytes."""
    size = (bits + 7) // 8
    if typ == "VISIBLE_STRING":
        if not isinstance(value, str):
            raise CoeError(f"{value!r}: a text is expected")
        b = value.encode("latin-1", "replace")
        if len(b) > size:
            raise CoeError(f"{value!r}: longer than {size} characters")
        return b
    if typ in HEX_TYPES:
        try:
            b = bytes.fromhex(str(value))
        except ValueError:
            raise CoeError(f"{value!r}: hex bytes are expected, e.g. \"01 A2\"") from None
        if len(b) > size:
            raise CoeError(f"{value!r}: longer than {size} bytes")
        return b if typ in ("OCTET_STRING", "UNICODE_STRING") else b.ljust(size, b"\0")
    if typ in ("REAL", "LREAL"):
        try:
            return struct.pack("<f" if typ == "REAL" else "<d", float(value))
        except (TypeError, ValueError, OverflowError):
            raise CoeError(f"{value!r}: a number is expected") from None
    try:
        n = int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError):
        raise CoeError(f"{value!r}: a whole number is expected") from None
    if not isinstance(value, str) and n != value:
        raise CoeError(f"{value!r}: a whole number is expected")
    lo, hi = (-(1 << bits - 1), (1 << bits - 1) - 1) if typ in SIGNED else (0, (1 << bits) - 1)
    if not lo <= n <= hi:
        raise CoeError(f"{value!r}: outside {lo} to {hi}")
    return n.to_bytes(size, "little", signed=typ in SIGNED)


def decode(b: bytes, typ: str, bits: int):
    """Device bytes as a value of the parameter file."""
    if typ == "VISIBLE_STRING":
        return b.rstrip(b"\0").decode("latin-1")
    if typ in HEX_TYPES:
        return b.hex(" ").upper()
    size = (bits + 7) // 8
    b = b[:size].ljust(size, b"\0")
    if typ in ("REAL", "LREAL"):
        v = struct.unpack("<f" if typ == "REAL" else "<d", b)[0]
        if v != v or v in (float("inf"), float("-inf")):
            return 0.0                                     # JSON has no such numbers
        return float(f"{v:.7g}") if typ == "REAL" else v
    n = int.from_bytes(b, "little") & ((1 << bits) - 1)
    return n - (1 << bits) if typ in SIGNED and n >> (bits - 1) else n


def _zero(typ, bits):
    if typ in HEX_TYPES:
        return bytes(bits // 8).hex(" ") if bits <= 512 else ""
    return "" if typ == "VISIBLE_STRING" else 0.0 if typ in ("REAL", "LREAL") else 0


# --- ESI -> parameter file ------------------------------------------------------------------------------------------

def _t(el, path, default=""):
    """A text; of several languages the English one."""
    if el is None:
        return default
    found = el.findall(path)
    x = next((e for e in found if e.get("LcId") == "1033"), found[0] if found else None)
    return x.text.strip() if x is not None and x.text else default


def _flags(el):
    """(access "ro"/"rw"/"wo", states it can be written in, [pdo, flags]) of a Flags element; None when there is none."""
    f = el.find("Flags") if el is not None else None
    if f is None:
        return None
    a = f.find("Access")
    access = (a.text or "ro").strip().lower() if a is not None else "ro"
    restrict = (a.get("WriteRestrictions") or "").lower() if a is not None else ""
    states = [s for s in STATES if not restrict or re.search(rf"(^|_){s}($|_)", restrict)]
    marks = []
    pdo = _t(f, "PdoMapping").upper()
    marks += ["outputs"] if "R" in pdo else []
    marks += ["inputs"] if "T" in pdo else []
    marks += ["backup"] if _t(f, "Backup") in ("1", "true") else []
    marks += ["setting"] if _t(f, "Setting") in ("1", "true") else []
    return access, states, marks


class _Types:
    def __init__(self, dictionaries):
        self.types = {}
        for d in dictionaries:
            for t in d.findall("DataTypes/DataType"):
                self.types.setdefault(_t(t, "Name"), t)

    def basic(self, name, depth=0):
        """(type name, data type index, bits, choices) of an entry's type: base types, texts, enumerations."""
        t = self.types.get(name)
        bits = num(_t(t, "BitSize"), 0) if t is not None else 0
        m = re.match(r"(STRING|VISIBLE_STRING|WSTRING|UNICODE_STRING|OCTET_STRING)\s*\(\s*(\d+)\s*\)", name)
        if m:
            kind = {"STRING": "VISIBLE_STRING", "WSTRING": "UNICODE_STRING"}.get(m[1], m[1])
            return kind, TYPES[kind], bits or int(m[2]) * (16 if kind == "UNICODE_STRING" else 8), None
        m = re.match(r"ARRAY\s*\[\s*(\d+)\s*\.\.\s*(\d+)\s*\]\s*OF\s+(\w+)", name)
        if m:
            kind = "UNICODE_STRING" if m[3] in ("UINT", "WORD") else "OCTET_STRING"
            return kind, TYPES[kind], bits or (int(m[2]) - int(m[1]) + 1) * BITS.get(m[3], 8), None
        if name in BITS:
            return name, TYPES[name], BITS[name], None
        base = _t(t, "BaseType") if t is not None else ""
        if base and base != name and depth < 8:
            kind, index, base_bits, _ = self.basic(base, depth + 1)
            m = re.match(r"DT([0-9A-Fa-f]{4})", name)
            choices = {str(num(_t(e, "Enum"))): _t(e, "Text") for e in t.findall("EnumInfo")}
            return kind, int(m[1], 16) if m else index, bits or base_bits, choices or None
        return "OCTET_STRING", TYPES["OCTET_STRING"], bits, None


def _value(info, typ, bits):
    """The default value of an Info element, or None."""
    if info is None:
        return None
    if info.find("DefaultData") is not None:
        try:
            return decode(bytes.fromhex(_t(info, "DefaultData")), typ, bits) if _t(info, "DefaultData") else None
        except ValueError:
            return None
    text = _t(info, "DefaultString") or _t(info, "DefaultValue")
    if not text:
        return None
    try:
        v = text if typ == "VISIBLE_STRING" or typ in HEX_TYPES else float(text) if typ in ("REAL", "LREAL") else num(text, None)
        return None if v is None else decode(encode(v, typ, bits), typ, bits)
    except (CoeError, ValueError):
        return None


def _entry(sub, name, typ, bits, flags, value, index=None, choices=None):
    access, states, marks = flags or ("ro", list(STATES), [])
    e = {"sub": sub, "name": name, "type": typ, "bits": bits, "access": access}
    if index is not None and index != TYPES.get(typ):
        e["type_index"] = f"0x{index:04X}"
    if "w" in access and len(states) < 3:
        e["write_in"] = states
    if marks:
        e["flags"] = marks
    if choices:
        e["choices"] = choices
    e["value"] = _zero(typ, bits) if value is None else value
    if value is None:
        e["_empty"] = True                                 # the ESI gives no value: _fill
    return e


def _padding(sub, bits):
    return {"sub": sub, "name": f"SubIndex {sub:03d}", "type": "PADDING", "bits": bits, "access": ""}


def _record_type(index):
    """The data type index devices give for a record (ETG.1000.6), as the recorded ctrlX I/O do."""
    special = {0x1018: 0x23, 0x10F1: 0x281, 0x10F3: 0x282, 0x1C32: 0x29, 0x1C33: 0x29, 0xF000: 0x2C}
    return special.get(index, 0x21 if 0x1600 <= index < 0x1C00 else 0x2A)


def _object(o, types):
    index = num(_t(o, "Index"), None)
    if index is None or not 0 <= index <= 0xFFFF:
        return None
    name, type_name = _t(o, "Name"), _t(o, "Type")
    own, info, t = _flags(o), o.find("Info"), types.types.get(type_name)
    subs = t.findall("SubItem") if t is not None else []
    out = {"index": f"0x{index:04X}", "name": name}
    if not subs:
        kind, ti, bits, choices = types.basic(type_name)
        bits = num(_t(o, "BitSize"), 0) or bits
        out.update(object="var", type=f"0x{ti:04X}", entries=[_entry(0, name, kind, bits, own, _value(info, kind, bits), ti, choices)])
        return out
    # array or record: the entries of the type, arrays expanded, gaps between them as padding (as devices report them)
    found, end, is_array, array_type = [], 0, False, 0
    for s in subs:
        sname, stype, flags = _t(s, "Name"), _t(s, "Type"), _flags(s) or own
        st, offs = types.types.get(stype), num(_t(s, "BitOffs"), end)
        arr = st.find("ArrayInfo") if st is not None else None
        if arr is not None and _t(s, "SubIdx") == "":
            is_array = True
            kind, ti, bits, choices = types.basic(_t(st, "BaseType"))
            array_type = ti
            first, n = num(_t(arr, "LBound"), 1), min(num(_t(arr, "Elements")), 254)
            found += [(first + i, f"SubIndex {first + i:03d}", kind, bits, flags, ti, choices, offs + i * bits) for i in range(n)]
            end = offs + n * bits
        else:
            kind, ti, bits, choices = types.basic(stype)
            bits = num(_t(s, "BitSize"), 0) or bits
            found.append((num(_t(s, "SubIdx"), len(found)), sname, kind, bits, flags, ti, choices, offs))
            end = offs + bits
    infos = info.findall("SubItem") if info is not None else []
    rest = list(infos)
    entries, at = [], 0
    for i, (sub, sname, kind, bits, flags, ti, choices, offs) in enumerate(found):
        if i < len(infos) and len(infos) == len(found):
            x = infos[i]                                       # same order as the type's (names can repeat)
        else:
            x = next((r for r in rest if _t(r, "Name") == sname), None)
            if x is not None:
                rest.remove(x)
        free = [n for n in range(entries[-1]["sub"] + 1 if entries else 0, sub)]
        if offs > at and free and sub > 1:
            entries.append(_padding(free[0], offs - at))
        entries.append(_entry(sub, sname, kind, bits, flags, _value(x.find("Info") if x is not None else None, kind, bits), ti, choices))
        at = 16 if sub == 0 else offs + bits                   # subindex 0 takes 16 bits
    total = num(_t(t, "BitSize"), 0)
    if total > at and not is_array and entries[-1]["sub"] < 32:   # 1C32/1C33 end at 32
        entries.append(_padding(entries[-1]["sub"] + 1, total - at))
    ti = array_type if is_array else _record_type(index)
    out.update(object="array" if is_array else "record", type=f"0x{ti:04X}", entries=entries)
    return out


def find_device(root, identity):
    """(Device element, note) for the bus device in an ESI: its revision, else the next lower one (else the lowest)."""
    vendor = num(_t(root, "Vendor/Id"))
    if vendor != identity.get("vendorId"):
        raise CoeError(f"the ESI is of vendor 0x{vendor:X}, the device is of vendor 0x{identity.get('vendorId') or 0:X}")
    product, revision, found, names = identity.get("productCode"), identity.get("revisionNumber") or 0, [], []
    for d in root.iter("Device"):
        t = d.find("Type")
        if t is None:
            continue
        names.append((t.text or "").strip())
        if num(t.get("ProductCode")) == product:
            found.append((num(t.get("RevisionNo")), d))
    if not found:
        raise CoeError(f"no device with product code 0x{product or 0:X} in this ESI; it has {', '.join(sorted(set(names))[:8]) or 'no devices'}")
    found.sort(key=lambda x: x[0])
    rev, dev = next((x for x in reversed(found) if x[0] <= revision), found[0])
    return dev, "" if rev == revision else f"The ESI has revision 0x{rev:X} of this device, the bus has 0x{revision:X}"


# CiA 402 drives: values for what their ESIs leave empty (a drive with encoder resolution 0 can't be used). A servo drive
# with a 20 bit encoder, position and velocity in increments. (index, subindex) of the first axis, the others are 0x800 apart.
DRIVE = {(0x605A, 0): 2, (0x605C, 0): 1, (0x605D, 0): 1, (0x605E, 0): 2, (0x6007, 0): 1, (0x6060, 0): 8, (0x6061, 0): 8,
         (0x6065, 0): 0xFFFFFFFF, (0x6072, 0): 3000, (0x6073, 0): 3000, (0x6075, 0): 5000, (0x6076, 0): 10000,
         (0x6079, 0): 320000, (0x607F, 0): 52428800, (0x6080, 0): 3000, (0x608F, 1): 1048576, (0x608F, 2): 1,
         (0x6090, 1): 1048576, (0x6090, 2): 1, (0x6091, 1): 1, (0x6091, 2): 1, (0x6092, 1): 1048576, (0x6092, 2): 1,
         (0x6096, 1): 1, (0x6096, 2): 1, (0x6097, 1): 1, (0x6097, 2): 1, (0x60A8, 0): 0x00B50000, (0x60A9, 0): 0x00B50300,
         (0x60AA, 0): 0x00B55700, (0x60C2, 1): 1, (0x60C2, 2): -3, (0x60E0, 0): 3000, (0x60E1, 0): 3000,
         (0x6502, 0): 0x3A0}                               # homing, cyclic position, velocity and torque


def _fill(objects: dict):
    """Values for entries the ESI gives none for: the number of entries in subindex 0, and for drives DRIVE ("assumed")."""
    drive = "0x6040" in objects
    for o in objects.values():
        index, last = int(o["index"], 16), o["entries"][-1]["sub"]
        for e in o["entries"]:
            if not e.pop("_empty", False):
                continue
            if o["object"] != "var" and e["sub"] == 0 and e["access"] == "ro":
                e["value"] = last
            elif drive:
                first = index if index < 0x6800 else 0x6000 + (index - 0x6000) % 0x800
                value = 0x20192 if index == 0x1000 else 1 if index in (0x1010, 0x1011) and e["sub"] == 1 \
                    else DRIVE.get((first, e["sub"])) if 0x6000 <= index < 0xA000 else None
                if value is not None:
                    try:
                        e["value"] = decode(encode(value, e["type"], e["bits"]), e["type"], e["bits"])
                        e["assumed"] = True
                    except CoeError:
                        pass


def from_esi(data: bytes, identity: dict, filename: str = "") -> dict:
    try:
        root = parse_xml(data)
    except XmlError as e:
        raise CoeError(str(e)) from None
    if root.tag != "EtherCATInfo":
        raise CoeError(f"not an ESI file (it starts with {root.tag}, an ESI with EtherCATInfo)")
    dev, note = find_device(root, identity)
    dicts = [p.find("Dictionary") for p in dev.findall("Profile") if p.find("Dictionary") is not None]
    if not any(d.findall("Objects/Object") for d in dicts):
        other = _t(dev, "Profile/DictionaryFile")
        raise CoeError("the ESI has no object dictionary for this device" + (f"; it refers to the file {other}" if other else ""))
    types, objects = _Types(dicts), {}
    for d in dicts:
        for o in d.findall("Objects/Object"):
            x = _object(o, types)
            if x:
                objects.setdefault(x["index"], x)
    _fill(objects)
    for e in objects.get("0x1018", {}).get("entries", []):      # what the bus says about the device, not the ESI
        key = {1: "vendorId", 2: "productCode", 3: "revisionNumber", 4: "serialNumber"}.get(e["sub"])
        if key and e["type"] != "PADDING" and identity.get(key):
            e["value"] = identity[key]
    d = {"format": FORMAT, "device": {"type": _t(dev, "Type"), "name": _t(dev, "Name"),
                                      "vendor": f"0x{identity['vendorId']:08X}", "product": f"0x{identity['productCode']:08X}",
                                      "revision": f"0x{num(dev.find('Type').get('RevisionNo')):08X}"},
         "source": filename, "objects": [objects[k] for k in sorted(objects)]}
    if note:
        d["note"] = note
    return d


# --- the ENI's startup writes ---------------------------------------------------------------------------------------

def startup(init_cmds) -> list:
    """The CoE InitCmds of an ENI device: [transitions, index, subindex, complete access, data]. Uploads (Ccs 2) don't count."""
    out = []
    for c in init_cmds if init_cmds is not None else []:
        if num(_t(c, "Ccs"), 1) != 1:
            continue
        try:
            data = bytes.fromhex(_t(c, "Data"))
        except ValueError:
            continue
        out.append([[(t.text or "").strip() for t in c.findall("Transition")], num(_t(c, "Index")), num(_t(c, "SubIndex")),
                    (c.get("CompleteAccess") or "").lower() in ("1", "true"), data])
    return out


def split(entries, sub, data) -> list:
    """(entry, bytes) for a complete access write from subindex 0 or 1 on: entries one after the other, bit by bit,
    subindex 0 in 16 bits."""
    n, at, out = int.from_bytes(data, "little"), 0, []
    for e in entries:
        if e["sub"] < sub:
            continue
        if at + e["bits"] > 8 * len(data):
            break
        out.append((e, ((n >> at) & ((1 << e["bits"]) - 1)).to_bytes((e["bits"] + 7) // 8, "little")))
        at += 16 if e["sub"] == 0 else e["bits"]
    return out


def add_startup(d: dict, writes: list):
    """The values the ENI's startup writes set, in the parameter file (marked), so the file shows what the device runs with."""
    objects = {int(o["index"], 16): o for o in d["objects"]}
    for _, index, sub, complete, data in writes:
        o = objects.get(index)
        if not o:
            continue
        parts = split(o["entries"], sub, data) if complete else [(e, data) for e in o["entries"] if e["sub"] == sub]
        for e, b in parts:
            if e["type"] != "PADDING":
                e["value"] = decode(b, e["type"], e["bits"])
                e.pop("assumed", None)
                e["startup"] = True


# --- parameter file <-> text, module form ------------------------------------------------------------------------------

def dump(d: dict) -> bytes:
    """JSON with one entry per line: readable in an editor, and differences show per entry."""
    js = lambda x: json.dumps(x, ensure_ascii=False)
    head = ",\n".join(f" {js(k)}: {js(v)}" for k, v in d.items() if k != "objects")
    objs = ",\n".join("  {" + ", ".join(f"{js(k)}: {js(v)}" for k, v in o.items() if k != "entries") + ', "entries": [\n'
                      + ",\n".join("   " + js(e) for e in o["entries"]) + "\n  ]}" for o in d["objects"])
    return ("{\n" + head + ',\n "objects": [\n' + objs + "\n ]\n}\n").encode()


def load(data: bytes, identity: dict) -> dict:
    """An uploaded parameter file, checked completely (compact), with messages naming the object."""
    try:
        d = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError) as e:
        raise CoeError(f"not a parameter file (JSON): {e}") from None
    if not isinstance(d, dict) or d.get("format") != FORMAT or not isinstance(d.get("objects"), list):
        raise CoeError(f'not a parameter file: "format" must be "{FORMAT}" and "objects" a list')
    dev = d.get("device") if isinstance(d.get("device"), dict) else {}
    for key, want in (("vendor", "vendorId"), ("product", "productCode")):
        if num(str(dev.get(key, "")), None) != identity.get(want):
            raise CoeError(f"the parameter file is for {dev.get('type') or 'another device'} ({key} {dev.get(key)}), "
                           f"the device has {key} 0x{identity.get(want) or 0:X}")
    compact(d)
    return d


def _int(v, lo, hi, what):
    n = v if isinstance(v, int) and not isinstance(v, bool) else num(v, None) if isinstance(v, str) else None
    if n is None or not lo <= n <= hi:
        raise CoeError(f"{what}: {v!r} is not a number from {lo} to {hi}")
    return n


def compact(d: dict) -> dict:
    """The parameter file for the module (modules/sdk/coe.rs): {"objects": [[index, data type, object code, name,
    [[subindex, data type, bits, access bits, name, value as hex, 1 = length can vary], ...]], ...]}; CoeError if it is not right."""
    out, seen = [], set()
    for o in d["objects"]:
        if not isinstance(o, dict) or not isinstance(o.get("entries"), list) or not o["entries"]:
            raise CoeError('every object needs "index" and "entries"')
        index = _int(o.get("index"), 0, 0xFFFF, "index")
        where = f"0x{index:04X}"
        if index in seen:
            raise CoeError(f"{where} is there twice")
        seen.add(index)
        code = OBJECT_CODES.get(o.get("object"))
        if code is None:
            raise CoeError(f'{where}: "object" must be "var", "array" or "record"')
        entries, last = [], -1
        for e in o["entries"]:
            if not isinstance(e, dict):
                raise CoeError(f"{where}: bad entry")
            sub = _int(e.get("sub"), 0, 255, f"{where}: sub")
            w = f"{where}:{sub}"
            if sub <= last:
                raise CoeError(f"{w}: the subindexes must go up")
            last = sub
            bits, typ = _int(e.get("bits"), 0, MAX_BITS, f"{w}: bits"), e.get("type")
            if typ == "PADDING":
                entries.append([sub, 0, bits, 0, str(e.get("name", "")), "", 0])
                continue
            if typ not in TYPES:
                raise CoeError(f"{w}: type {typ!r} is not known")
            if typ in BITS and not 1 <= bits <= BITS[typ]:
                raise CoeError(f"{w}: {bits} bits do not fit {typ}")
            access = e.get("access")
            if access not in ("ro", "rw", "wo"):
                raise CoeError(f'{w}: "access" must be "ro", "rw" or "wo"')
            states, marks = e.get("write_in", list(STATES)), e.get("flags", [])
            if not isinstance(states, list) or not isinstance(marks, list):
                raise CoeError(f'{w}: "write_in" and "flags" are lists')
            a = (0x07 if "r" in access else 0) | sum(0x08 << i for i, s in enumerate(STATES) if "w" in access and s in states)
            a |= sum(b for m, b in (("outputs", 0x40), ("inputs", 0x80), ("backup", 0x100), ("setting", 0x200)) if m in marks)
            try:
                value = encode(e.get("value", _zero(typ, bits)), typ, bits)
            except CoeError as x:
                raise CoeError(f"{w} {e.get('name', '')}: {x}") from None
            t = _int(e["type_index"], 0, 0xFFFF, f"{w}: type_index") if "type_index" in e else TYPES[typ]
            entries.append([sub, t, bits, a, str(e.get("name", "")), value.hex(), int(typ in ("VISIBLE_STRING", "OCTET_STRING", "UNICODE_STRING"))])
        out.append([index, _int(o.get("type"), 0, 0xFFFF, f"{where}: type"), code, str(o.get("name", "")), entries])
    out.sort(key=lambda o: o[0])
    return {"objects": out}
