# SPDX-License-Identifier: MIT

"""Hybrid mode: the simulated devices on the wire, behind the real ones.

The realtime bundle answers the real master's frames on a network port (native/bundle/esc.h: the devices' EtherCAT chips).
What the master waits for with a timeout of its own is done here, outside the cycle: EtherCAT state changes and the mailbox.

  check(bus, names)      which devices can be simulated, and whether the chosen ones are at the end of the line
  Plan                   what the bundle needs per device: EEPROM, where its process data is in the chip and in the images
  Line                   the answers: state requests -> the device's module, CoE -> the module or a small dictionary,
                         SoE -> the module
"""

import struct
import threading
import time

from app import sii
from app.eni import num

TICK_US = 2000                        # the scheduler task's cycle time in hybrid mode: how long a frame waits at most. At 1 ms MOTION's task
                                      # (same core, up to 0.85 ms) pushed it out of its slot; at the bus cycle an answer could come too late
INIT, PREOP, BOOT, SAFEOP, OP = 1, 2, 3, 4, 8
RAM = 0x0F00                          # process data from here on: simple I/O devices have it in the digital output registers
ERROR = 0x10
# AL status codes (ETG.1000.6)
INVALID_CHANGE, UNKNOWN_STATE, NO_BOOT, BAD_MAILBOX, BAD_OUTPUTS, BAD_INPUTS, NO_MODULE = 0x11, 0x12, 0x13, 0x16, 0x1D, 0x1E, 0x01
CODES = {0x1B: "no outputs from the master any more (watchdog)", INVALID_CHANGE: "invalid state change", UNKNOWN_STATE: "unknown state", NO_BOOT: "no bootstrap",
         BAD_MAILBOX: "wrong mailbox sync managers", BAD_OUTPUTS: "wrong outputs sync manager", BAD_INPUTS: "wrong inputs sync manager", NO_MODULE: "the device's module failed"}


class LineError(ValueError):
    pass


def commands(d) -> list:
    """The ENI's register writes of one device: [(transitions, register address, data)]."""
    out = []
    for c in d.xml.findall("InitCmds/InitCmd"):
        data = (c.findtext("Data") or "").strip()
        if num(c.findtext("Cmd")) in (2, 5, 8) and data:
            try:
                out.append(({t.text for t in c.findall("Transition")}, num(c.findtext("Ado")), bytes.fromhex(data)))
            except ValueError:
                pass
    return out


def sync_managers(d) -> dict:
    """number -> (start, length, control, the state the master sets it for)."""
    out = {}
    for transitions, ado, data in commands(d):
        state = next((s for t, s in (("IP", PREOP), ("PS", SAFEOP), ("SO", OP)) if t in transitions), None)
        if 0x800 <= ado < 0x840 and len(data) == 8 and data[6] & 1 and state:
            out[(ado - 0x800) // 8] = struct.unpack("<HHB", data[:5]) + (state,)
    return out


def copies(d) -> list:
    """[(output?, bit in the chip's memory, bit in the process image, bits)] from the FMMUs the master sets."""
    found = {True: [], False: []}
    for transitions, ado, data in commands(d):
        if not (0x600 <= ado < 0x680 and len(data) == 16 and data[12] & 1 and transitions & {"IP", "PS"}):
            continue
        start, length, first, last, phys, bit, kind = struct.unpack("<IHBBHBB", data[:12])
        bits = (length - 1) * 8 + last - first + 1
        if phys < RAM or bits <= 0:                       # the mailbox state bit: a register
            continue
        for out in (True, False):
            if kind & (2 if out else 1):
                found[out].append((start * 8 + first, phys * 8 + bit, bits))
    rows = []
    for out, pd in ((True, d.pd_out), (False, d.pd_in)):
        if not pd or not pd[1]:
            continue
        if not found[out]:
            raise LineError(f"{d.name}: the ENI maps no {'outputs' if out else 'inputs'} (FMMU)")
        base = min(x[0] for x in found[out])
        for logical, ram, bits in found[out]:
            bits = min(bits, pd[1] - (logical - base))
            if bits > 0:
                rows.append((out, ram, pd[0] + logical - base, bits))
    return rows


def why_not(d) -> str:
    """Why a device can't be simulated on the wire yet ("": it can)."""
    try:
        copies(d)
    except LineError as e:
        return str(e)
    return ""


def check(bus, names) -> str:
    """"" or what is wrong with this choice of simulated devices."""
    names = set(names)
    unknown = names - {d.name for d in bus.devices}
    if unknown:
        return f"not on the bus: {', '.join(sorted(unknown))}"
    if not names:
        return "no device is set to Simulated"
    first = None
    for d in bus.devices:
        if d.name in names:
            if why_not(d):
                return f"{d.name}: {why_not(d)}"
            first = first or d
        elif first:
            return f"{d.name} is real and comes after {first.name}, which is simulated: the simulated devices must be the last ones on the line"
    return ""


class Plan:
    """The simulated part of the line for the bundle."""

    def __init__(self, bus, names):
        error = check(bus, names)
        if error:
            raise LineError(error)
        self.devices = [d for d in bus.devices if d.name in set(names)]
        self.sms = [sync_managers(d) for d in self.devices]

    def setup(self) -> bytes:
        b = struct.pack("<I", len(self.devices))
        for d, sms in zip(self.devices, self.sms):
            rom, rows = sii.build(d, sms), copies(d)
            b += struct.pack("<I", len(rom)) + rom + struct.pack("<BI", bool(d.dc), len(rows)) + b"".join(struct.pack("<BIII", *r) for r in rows)
        return b


# --- the mailbox ------------------------------------------------------------------------------------------------------

ABORTS = (("write only", 0x06010001), ("read only", 0x06010002), ("does not exist in the object dictionary", 0x06020000), ("Subindex does not exist", 0x06090011),
          ("too long", 0x06070012), ("too short", 0x06070013), ("out of range", 0x06090030), ("device state", 0x08000022), ("Unsupported access", 0x06010000))
TOGGLE, NO_COMMAND, GENERAL = 0x05030000, 0x05040001, 0x08000000
LISTS = ("length", "all", "rxPDOMap", "txPDOMap", "storedForReplacement", "startupParam")


class Abort(Exception):
    def __init__(self, code):
        super().__init__(f"0x{code:08X}")
        self.code = code


# SoE (ETG.1000.6, Sercos): the elements of a parameter in the order they are sent, and the modules' errors
ELEMENTS = ((0x01, "dataState"), (0x02, "name"), (0x04, "attribute"), (0x08, "unit"), (0x10, "minValue"), (0x20, "maxValue"), (0x40, "value"))
SOE_ERRORS = (("Does not exist", 0x1001), ("Element not supported", 0x1009), ("No unit", 0x4001), ("No minimum", 0x5001), ("No maximum", 0x6001),
              ("write protected", 0x7004), ("not readable", 0x7001))
SOE_GENERAL = 0x7009                  # the operation data can't be changed or read now


class SoeError(Exception):
    def __init__(self, code):
        super().__init__(f"0x{code:04X}")
        self.code = code


class SmallDictionary:
    """For a device whose module has no object dictionary: who it is, its PDO assignment, and whatever the master writes at
    start-up (the ENI's startup parameters), so that the bus comes up without an ESI."""

    def __init__(self, d):
        i = d.identity
        self.v = {(0x1000, 0): bytes(4), (0x1008, 0): d.name.encode("latin-1", "replace"), (0x1018, 0): b"\x04",
                  **{(0x1018, n): struct.pack("<I", i[k]) for n, k in enumerate(("vendorId", "productCode", "revisionNumber", "serialNumber"), 1)}}
        for index, direction in ((0x1C12, "Rx"), (0x1C13, "Tx")):
            self._list(index, [p.index for p in d.pdos if p.direction == direction])
        for p in d.pdos:                              # what is in each PDO
            self._list(p.index, [e.index << 16 | (e.sub & 0xFF) << 8 | e.bitlen & 0xFF for e in p.entries], "<I")
        self.own = {p.index for p in d.pdos} | {0x1C12, 0x1C13} | {num(c.findtext("Index")) for c in (d.coe_init if d.coe_init is not None else [])
                                                                   if 0x1600 <= num(c.findtext("Index")) < 0x1C00}
        self.whole = {}

    def _list(self, index, values, form="<H"):
        for k in [k for k in self.v if k[0] == index]:
            del self.v[k]
        self.v[(index, 0)] = bytes([len(values)])
        self.v.update({(index, n): struct.pack(form, x) for n, x in enumerate(values, 1)})

    def request(self, node, op, req) -> dict:
        key = (req.get("objectIndex"), req.get("subIndex") or 0)
        whole = "completeAccess" in str(req.get("flags", ""))
        if node != "sdo":
            raise Abort(GENERAL)
        if op == "write":
            data = bytes(req["data"])
            if whole:
                self.whole[key[0]] = data
                form = "<H" if key[0] in (0x1C12, 0x1C13) else "<I"
                if key[0] in self.own and key[1] == 0 and len(data) >= 2:
                    size = struct.calcsize(form)
                    self._list(key[0], [struct.unpack_from(form, data, 2 + size * i)[0] for i in range(min(data[0], (len(data) - 2) // size))], form)
            else:
                self.v[key] = data
            return {"response": {}}
        data = self.whole.get(key[0]) if whole else self.v.get(key)
        if data is None and whole and key[0] in self.own and (key[0], 0) in self.v:
            data = self.v[key[0], 0].ljust(2, b"\0") + b"".join(self.v[key[0], n] for n in range(1, self.v[key[0], 0][0] + 1) if (key[0], n) in self.v)
        if data is None:
            raise Abort(0x06090011 if any(k[0] == key[0] for k in self.v) else 0x06020000)
        return {"response": {"data": list(data)}}


class Mailbox:
    """One device's mailbox (ETG.1000.6): CoE with SDO and SDO information, SoE, and of EoE only the
    network address the master sets at start-up (Ethernet frames go nowhere); everything else is refused."""

    def __init__(self, device, ask, size: int):
        self.ask, self.size = ask, size              # ask(protocol, node, op, request) -> {"response"} / {"error"} / None (no module for it)
        self.protocols = set(device.protocols)
        self.small = SmallDictionary(device)
        self.count, self.last = 0, b""
        self.up, self.down, self.toggle = None, None, 0
        self.soe_in = bytearray()                     # an SoE write that comes in parts

    def handle(self, box: bytes) -> list:
        """A request as it came -> the answers, ready to send."""
        if len(box) < 6:
            return []
        length, kind = struct.unpack_from("<H", box)[0], box[5]
        body = box[6:6 + length]
        if kind & 0x70 and box[:6 + length] == self.last:
            return []                                # sent again because the first one got no working counter
        self.last = box[:6 + length]
        if len(body) < length:
            return [self._box(0, struct.pack("<HH", 1, 8))]      # wrong size
        if kind & 0x0F == 5 and "SoE" in self.protocols and length >= 4:
            return self._soe(body)
        if kind & 0x0F == 2 and "EoE" in self.protocols and length >= 4:
            answer = {2: 3, 4: 5}.get(body[0] & 0x0F)            # set address / set filter -> done; Ethernet frames: dropped
            return [self._box(2, struct.pack("<HH", answer, 0))] if answer else []
        if kind & 0x0F != 3 or "CoE" not in self.protocols or length < 2:
            return [self._box(0, struct.pack("<HH", 1, 2))]      # protocol not supported
        service = struct.unpack_from("<H", body)[0] >> 12
        if service == 2:
            try:
                r = self._sdo(body[2:].ljust(8, b"\0"))
            except Abort as e:
                self.up = self.down = None
                return [self._coe(2, b"\x80" + body[3:6].ljust(3, b"\0") + struct.pack("<I", e.code))]
            return [self._coe(3, r)] if r else []
        if service == 8:
            return self._info(body[2:])
        return [self._box(0, struct.pack("<HH", 1, 3))]          # invalid header

    def _box(self, kind, body):
        self.count = self.count % 7 + 1
        return struct.pack("<HHBB", len(body), 0, 0, kind | self.count << 4) + body

    def _coe(self, service, body):
        return self._box(3, struct.pack("<H", service << 12) + body)

    def _call(self, node, op, request) -> dict:
        r = self.ask("CoE", node, op, request)
        if r is None:
            r = self.small.request(node, op, request)
        elif "does not exist in the object dictionary" in r.get("error", "") and node == "sdo" and request.get("objectIndex") in self.small.own:
            # PDOs of plugged modules (Elmo: 0x1600, 0x1A00, ...) are in the ENI, not in the ESI's dictionary; refused, the master
            # would not get the device out of PreOp
            r = self.small.request(node, op, request)
        if "error" in r:
            raise Abort(next((code for text, code in ABORTS if text in r["error"]), GENERAL))
        return r.get("response") or {}

    def _soe(self, b: bytes) -> list:
        """Read or write one parameter. Header: opcode (3 bits), more parts follow, error, drive number (3 bits); the elements;
        the IDN, or while more parts follow their number."""
        op, more, drive, elements, idn = b[0] & 7, b[0] & 8, b[0] >> 5, b[1], struct.unpack_from("<H", b, 2)[0]
        if op not in (1, 3):
            return []                                # answers and notifications
        head = op + 1 | drive << 5
        try:
            if op == 3:
                self.soe_in += b[4:]
                if len(self.soe_in) > 1 << 18:
                    self.soe_in = bytearray()
                    raise SoeError(0x7003)           # too long
                if more:
                    return []
            data, self.soe_in = bytes(self.soe_in), bytearray()
            if drive:
                raise SoeError(0x1001)
            if op == 3:
                names = [n for bit, n in ELEMENTS if elements & bit]
                if len(names) != 1:
                    raise SoeError(0x1009)
                self._soe_call("write", {"idn": idn, "elementFlags": names[0], "data": list(data)})
                return [self._box(5, struct.pack("<BBH", head, elements, idn))]
            if not elements or elements & 0x80:
                raise SoeError(0x1009)
            data = b"".join(bytes(self._soe_call("read", {"idn": idn, "elementFlags": n}).get("data") or []) for bit, n in ELEMENTS if elements & bit)
        except SoeError as e:
            return [self._box(5, struct.pack("<BBHH", head | 0x10, elements, idn, e.code))]
        room = self.size - 10
        parts = [data[i:i + room] for i in range(0, len(data), room)] or [b""]
        left = len(parts) - 1
        return [self._box(5, struct.pack("<BBH", head | (8 if i < left else 0), elements, left - i if i < left else idn) + p) for i, p in enumerate(parts)]

    def _soe_call(self, op, request) -> dict:
        r = self.ask("SoE", "", op, request)
        if r is None:
            raise SoeError(0x1001)
        if "error" in r:
            raise SoeError(next((code for text, code in SOE_ERRORS if text in r["error"]), SOE_GENERAL))
        return r.get("response") or {}

    def _write(self, index, sub, whole, data):
        self._call("sdo", "write", {"objectIndex": index, "subIndex": sub, "data": list(data), **({"flags": "completeAccess"} if whole else {})})

    def _sdo(self, b: bytes) -> bytes:
        cmd, index, sub = b[0], struct.unpack_from("<H", b, 1)[0], b[3]
        what, whole = cmd >> 5, bool(cmd & 0x10)
        if what == 1:                                # write
            self.down = None
            if cmd & 2:
                data = b[4:8 - (cmd >> 2 & 3)] if cmd & 1 else b[4:8]
            else:
                size, data = struct.unpack_from("<I", b, 4)[0], b[8:]
                if size > 1 << 20:
                    raise Abort(0x06070012)
                if len(data) < size:
                    self.down, self.toggle = [index, sub, whole, size, bytearray(data)], 0
                    return bytes([0x60 | cmd & 0x10]) + b[1:4] + bytes(4)
                data = data[:size]
            self._write(index, sub, whole, data)
            return bytes([0x60 | cmd & 0x10]) + b[1:4] + bytes(4)
        if what == 0:                                # the next part of it
            if not self.down:
                raise Abort(NO_COMMAND)
            if cmd & 0x10 != self.toggle:
                raise Abort(TOGGLE)
            self.toggle ^= 0x10
            part = b[1:]
            if len(part) == 7:
                part = part[:7 - (cmd >> 1 & 7)]
            self.down[4] += part
            if len(self.down[4]) > self.down[3]:
                raise Abort(0x06070012)
            if cmd & 1:
                i, s, w, size, data = self.down
                self.down = None
                if len(data) != size:
                    raise Abort(0x06070013)
                self._write(i, s, w, data)
            return bytes([0x20 | cmd & 0x10]) + bytes(7)
        if what == 2:                                # read
            req = {"objectIndex": index, "subIndex": sub, **({"flags": "completeAccess"} if whole else {})}
            data = bytes(self._call("sdo", "read", req).get("data") or [])
            self.up = None
            if 0 < len(data) <= 4 and not whole:
                return bytes([0x43 | 4 - len(data) << 2]) + b[1:4] + data.ljust(4, b"\0")
            room = self.size - 16
            if len(data) > room:
                self.up, self.toggle = data[room:], 0
            return bytes([0x41 | cmd & 0x10]) + b[1:4] + struct.pack("<I", len(data)) + data[:room]
        if what == 3:
            if self.up is None:
                raise Abort(NO_COMMAND)
            if cmd & 0x10 != self.toggle:
                raise Abort(TOGGLE)
            self.toggle ^= 0x10
            part, rest = self.up[:self.size - 9], self.up[self.size - 9:]
            self.up = rest or None
            return bytes([cmd & 0x10 | max(0, 7 - len(part)) << 1 | (0 if rest else 1)]) + part.ljust(7, b"\0")
        self.up = self.down = None                   # the master gave up
        return b""

    def _info(self, b: bytes) -> list:
        op = b[0] & 0x7F if b else 0
        try:
            if op == 1 and len(b) >= 6:
                kind = struct.unpack_from("<H", b, 4)[0]
                if kind >= len(LISTS):
                    raise Abort(0x06010000)
                indices = self._call("object_dictionary_list", "read", {"listType": LISTS[kind]}).get("indices") or []
                data = struct.pack(f"<H{len(indices)}H", kind, *indices)
            elif op == 3 and len(b) >= 6:
                data = bytes(self._call("object_description", "read", {"objectIndex": struct.unpack_from("<H", b, 4)[0]})["data"])
            elif op == 5 and len(b) >= 7:
                data = bytes(self._call("entry_description", "read", {"objectIndex": struct.unpack_from("<H", b, 4)[0], "subIndex": b[6]})["data"])
            else:
                raise Abort(GENERAL)
        except Abort as e:
            return [self._coe(8, struct.pack("<BBHI", 7, 0, 0, e.code))]
        room = (self.size - 12) & ~1
        parts = [data[i:i + room] for i in range(0, len(data), room)] or [b""]
        left = len(parts) - 1
        return [self._coe(8, struct.pack("<BBH", op + 1 | (0x80 if i < left else 0), 0, left - i) + p) for i, p in enumerate(parts)]


# --- the line -----------------------------------------------------------------------------------------------------------

class Line:
    """take() -> bytes and give(bytes) -> bytes reach the chips (the bundle, or tests/test_line.py). sim: app/sim.py."""

    def __init__(self, sim, plan, take, give, log=print):
        self.sim, self.plan, self._take, self._give, self.log = sim, plan, take, give, log
        self.state = [INIT] * len(plan.devices)
        self.code = [0] * len(plan.devices)
        self.boxes = [Mailbox(d, self._ask(d.position), sms.get(1, (0, 0))[1]) for d, sms in zip(plan.devices, plan.sms)]
        self.waiting = [[] for _ in plan.devices]      # answers the master has not fetched the one before of
        self.stop_event = threading.Event()
        self.thread = None
        self.error = ""

    def _ask(self, pos):
        def ask(protocol, node, op, request):
            with self.sim.lock:
                return self.sim.devices.mailbox(pos, protocol, op, request, node) if self.sim.devices else None
        return ask

    def start(self):
        self.thread = threading.Thread(target=self._run, name="line", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(5)

    def _run(self):
        active = 0.0
        while not self.stop_event.is_set():
            try:
                if self.step():
                    active = time.monotonic()
                self.error = ""
            except Exception as e:
                if str(e) != self.error:
                    self.log(f"hybrid line: {e}")
                self.error = str(e)
                self.stop_event.wait(0.5)
            self.stop_event.wait(0.003 if time.monotonic() - active < 2 else 0.01)

    def step(self) -> int:
        """Everything the master asked for since the last time."""
        b = self._take()
        n, p, actions = struct.unpack_from("<I", b)[0], 4, []
        for _ in range(n):
            kind, i, value, size = struct.unpack_from("<BIHI", b, p)
            data = b[p + 11:p + 11 + size]
            p += 11 + size
            if kind == 1:
                actions.append(struct.pack("<BIHH", 1, i, *self.request(i, value, data)))
            elif kind == 2:
                self._go(i, SAFEOP)
                self.code[i] = 0x1B
                self.state[i] = SAFEOP | ERROR
                self.log(f"{self.plan.devices[i].name}: Op -> SafeOp: {CODES[0x1B]}")
            elif kind == 3 and self.state[i] & 0x0F != INIT:
                self.waiting[i] += self.boxes[i].handle(data)
        mails = [i for i, w in enumerate(self.waiting) if w]
        out = actions + [struct.pack("<BII", 2, i, len(self.waiting[i][0])) + self.waiting[i][0] for i in mails]
        if out:
            done = self._give(struct.pack("<I", len(out)) + b"".join(out))
            for k, i in enumerate(mails):
                if done[len(actions) + k]:
                    self.waiting[i].pop(0)
        return n + len(out)

    def request(self, i, value, sms: bytes) -> tuple:
        """The master asks for a state -> (AL status, code)."""
        want, cur, d = value & 0x0F, self.state[i] & 0x0F, self.plan.devices[i]
        if self.state[i] & ERROR and not value & ERROR and want >= cur:
            return self.state[i], self.code[i]         # the error must be acknowledged first
        code = 0
        if want == BOOT:
            code = NO_BOOT
        elif want not in (INIT, PREOP, SAFEOP, OP):
            code = UNKNOWN_STATE
        elif want > cur and want != cur * 2:
            code = INVALID_CHANGE
        elif want > cur:
            code = self._sync_managers_wrong(i, want, sms)
        if not code and want != cur:
            if want == INIT or cur == INIT:
                self.waiting[i] = []
                self.boxes[i].__init__(d, self.boxes[i].ask, self.boxes[i].size)
            if not self._go(i, want):
                code = NO_MODULE
        new = cur | ERROR if code else want
        if code:
            self.log(f"{d.name}: state {want} refused: {CODES[code]}")
        self.state[i], self.code[i] = new, code
        return new, code

    def _go(self, i, al) -> bool:
        return self.sim.device_state_by_line(self.plan.devices[i].position, al)

    def _sync_managers_wrong(self, i, want, regs: bytes) -> int:
        for n, (start, length, control, state) in self.plan.sms[i].items():
            if state != want:
                continue
            s, size, c = struct.unpack_from("<HHB", regs, 8 * n)
            if not regs[8 * n + 6] & 1 or size != length or s != start or c & 0x0F != control & 0x0F:
                return BAD_MAILBOX if control & 3 == 2 else BAD_OUTPUTS if control & 0x0C == 4 else BAD_INPUTS
        return 0
