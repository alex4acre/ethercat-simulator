# SPDX-License-Identifier: MIT

"""Hybrid mode without hardware: the devices' EtherCAT chips (native/bundle/esc.h, built here) and app/line.py against a small
master that sends what the real one sends: the start-up commands of a real ENI (the X3's 8-device bus), with their checks."""

import ctypes
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

from app import line, wasmhost
from app.eni import Bus, num
from app.recording import Recording
from app.sim import Sim

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
DATA = os.path.join(SRC, "app", "data")
ENI = os.path.join(HERE, "data", "x3-8dev.xml")
IO = ["buscoupler", "DigIn", "Digout", "AnalogIn", "AnalogOut"]
MS = 1000000


def library():
    out = os.path.join(tempfile.gettempdir(), f"ecat-sim-esc-{os.getpid()}.so")
    subprocess.run(["g++", "-std=c++17", "-O1", "-g", "-Wall", "-Werror", "-shared", "-fPIC", "-o", out, os.path.join(SRC, "native", "bundle", "esc_test.cpp")], check=True)
    lib = ctypes.CDLL(out)
    os.remove(out)
    lib.line_new.restype = ctypes.c_void_p
    for f, args, res in (("line_delete", [ctypes.c_void_p], None), ("line_setup", [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t], ctypes.c_int),
                         ("line_frame", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int64], ctypes.c_int),
                         ("line_outputs", [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p], None), ("line_inputs", [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p], None),
                         ("line_watch", [ctypes.c_void_p, ctypes.c_int64], None), ("line_take", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t], ctypes.c_size_t),
                         ("line_give", [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int64], ctypes.c_size_t)):
        getattr(lib, f).argtypes, getattr(lib, f).restype = args, res
    return lib


LIB = library()


class Wire:
    """The chips, with the bundle's cycle done by hand."""

    def __init__(self, bus, names, sim=None):
        self.bus, self.sim, self.now = bus, sim, 10 ** 12
        self.l = LIB.line_new()
        plan = line.Plan(bus, names)
        s = plan.setup()
        assert LIB.line_setup(self.l, s, len(s)) == 0
        self.n = len(plan.devices)
        self.lines = []
        self.line = line.Line(sim, plan, self._take, self._give, self.lines.append) if sim else None

    def close(self):
        LIB.line_delete(self.l)

    def _take(self):
        b = ctypes.create_string_buffer(1 << 16)
        n = LIB.line_take(self.l, b, len(b))
        return b.raw[:n]

    def _give(self, q):
        b = ctypes.create_string_buffer(1 << 16)
        n = LIB.line_give(self.l, q, len(q), b, self.now)
        return b.raw[:n]

    def frame(self, f: bytes) -> bytes:
        b = ctypes.create_string_buffer(f, len(f))
        self.now += MS
        self.back = LIB.line_frame(self.l, b, len(f), self.now)
        return b.raw

    def send(self, *datagrams) -> list:
        """(cmd, address as 4 bytes, data) -> [(address, data, working counter, irq)]"""
        body = b""
        for i, (cmd, adr, data) in enumerate(datagrams):
            body += struct.pack("<BB4sHH", cmd, i, adr, len(data) | (0x8000 if i < len(datagrams) - 1 else 0), 0) + data + b"\0\0"
        f = self.frame(b"\xff" * 6 + b"\x00\x01\x02\x03\x04\x05" + b"\x88\xa4" + struct.pack("<H", len(body) | 0x1000) + body)
        out, p = [], 16
        for _, _, data in datagrams:
            adr, _, irq = struct.unpack_from("<4sHH", f, p + 2)
            out.append((adr, f[p + 10:p + 10 + len(data)], struct.unpack_from("<H", f, p + 10 + len(data))[0], irq))
            p += 12 + len(data)
        return out

    def reg(self, cmd, adp, ado, data):
        a, d, wkc, _ = self.send((cmd, struct.pack("<HH", adp & 0xFFFF, ado), data))[0]
        return d, wkc

    def cycle(self):
        """What the bundle does after the frames."""
        LIB.line_watch(self.l, self.now)
        if self.sim:
            out, inp = self.sim.images["output"], self.sim.images["input"]
            o, n = (ctypes.c_char * len(out)).from_buffer(out), (ctypes.c_char * len(inp)).from_buffer(inp)
            for i in range(self.n):
                LIB.line_outputs(self.l, i, o)
            del o, n
            self.sim.devices.cycle()
            n = (ctypes.c_char * len(inp)).from_buffer(inp)
            for i in range(self.n):
                LIB.line_inputs(self.l, i, n)
            del n


class Master:
    """Takes the bus to a state with the ENI's own commands."""

    def __init__(self, wire, root, devices):
        self.w, self.root, self.devices = wire, root, devices
        self.count = 0
        self.sdo_errors = []
        self.soe_writes = 0

    def command(self, c, name, where):
        cmd, adp, ado = num(c.findtext("Cmd")), num(c.findtext("Adp")), num(c.findtext("Ado"))
        data = bytes.fromhex(c.findtext("Data")) if c.findtext("Data") else bytes(num(c.findtext("DataLength")))
        v = c.find("Validate")
        for _ in range(60):
            d, wkc = self.w.reg(cmd, adp, ado, data)
            self.w.line.step()
            if c.findtext("Cnt") and wkc != int(c.findtext("Cnt")):
                raise AssertionError(f"{name}: {c.findtext('Comment')}: working counter {wkc}")
            if v is None:
                return
            want, mask = bytes.fromhex(v.findtext("Data")), bytes.fromhex(v.findtext("DataMask") or "FF" * len(data))
            if all(a & m == b & m for a, b, m in zip(d, want, mask)):
                return
        raise AssertionError(f"{name} {where}: {c.findtext('Comment')}: {d.hex()} instead of {v.findtext('Data')}")

    def go(self, *transitions):
        for t in transitions:
            for c in self.root.findall("Config/Master/InitCmds/InitCmd"):
                if t in [x.text for x in c.findall("Transition")] and c.findtext("BeforeSlave") == "1":
                    self.command(c, "master", t)
            for d in self.devices:
                cmds = [c for c in d.xml.findall("InitCmds/InitCmd") if t in [x.text for x in c.findall("Transition")]]
                state = [c for c in cmds if "device state" in c.findtext("Comment")] if t in ("PS", "SO") else []
                for c in [c for c in cmds if c not in state]:
                    self.command(c, d.name, t)
                for c in d.coe_init.findall("InitCmd") if d.coe_init is not None and t != "IP" else []:
                    if t in [x.text for x in c.findall("Transition")]:
                        whole = 0x10 if c.get("CompleteAccess") == "1" else 0
                        data = bytes.fromhex(c.findtext("Data"))
                        r = self.sdo(d, bytes([0x21 | whole]) + struct.pack("<HBI", num(c.findtext("Index")), num(c.findtext("SubIndex")), len(data)) + data)
                        if r[2] == 0x80:
                            self.sdo_errors.append((d.name, r.hex()))
                for c in d.soe_init.findall("InitCmd") if d.soe_init is not None else []:
                    if t in [x.text for x in c.findall("Transition")]:
                        r = self.soe(d, 3, num(c.findtext("IDN")), num(c.findtext("Elements")), bytes.fromhex(c.findtext("Data")))
                        self.soe_writes += 1
                        if r[0] & 0x10:
                            self.sdo_errors.append((d.name, c.findtext("Comment"), r.hex()))
                for c in state:
                    self.command(c, d.name, t)

    def mailbox(self, d, kind, body):
        """One request, one answer: header and body."""
        sms = line.sync_managers(d)
        self.count = self.count % 7 + 1
        box = (struct.pack("<HHBB", len(body), 0, 0, kind | self.count << 4) + body).ljust(sms[0][1], b"\0")
        assert self.w.reg(5, d.phys_addr, sms[0][0], box)[1] == 1
        return self.answer(d)

    def waiting(self, d):
        """Is there an answer? Seen as the real master does: one bit per device in a cyclic LRD, through the FMMU the ENI sets."""
        bit = int(d.xml.findtext("Mailbox/Recv/StatusBitAddr"))
        base = next(num(c.findtext("Addr")) for c in self.root.findall("Config/Cyclic/Frame/Cmd") if c.findtext("Cmd") == "10" and c.findtext("DataLength") == "1")
        return self.w.send((10, struct.pack("<I", base + bit // 8), b"\0"))[0][1][0] >> bit % 8 & 1

    def answer(self, d):
        sms = line.sync_managers(d)
        for _ in range(5):
            self.w.line.step()
            if self.waiting(d):
                r, wkc = self.w.reg(4, d.phys_addr, sms[1][0], bytes(sms[1][1]))
                assert wkc == 1
                return r[5] & 0x0F, r[6:6 + struct.unpack_from("<H", r)[0]]
        raise AssertionError("no answer in the mailbox")

    def soe(self, d, op, idn, elements, data=b"", drive=0):
        """-> the SoE answer: opcode and error bit, elements, IDN or the parts still to come, data."""
        kind, r = self.mailbox(d, 5, struct.pack("<BBH", op | drive << 5, elements, idn) + data)
        assert kind == 5, (kind, r)
        return r

    def sdo(self, d, request):
        """-> the CoE answer: 2 bytes header, then the SDO."""
        kind, r = self.mailbox(d, 3, b"\0\x20" + request)
        assert kind == 3, (kind, r)
        return r

    def upload(self, d, index, sub, whole=0):
        r = self.sdo(d, bytes([0x40 | whole]) + struct.pack("<HBI", index, sub, 0))
        if r[2] == 0x80:
            return struct.unpack_from("<I", r, 6)[0]
        if r[2] & 2:
            return r[6:10 - (r[2] >> 2 & 3)]
        size, data, toggle = struct.unpack_from("<I", r, 6)[0], r[10:], 0
        while len(data) < size:
            r = self.sdo(d, bytes([0x60 | toggle]) + bytes(7))
            assert r[2] >> 5 == 0 and r[2] & 0x10 == toggle
            part = r[3:]
            data += part[:7 - (r[2] >> 1 & 7)] if len(part) == 7 else part
            toggle ^= 0x10
            assert bool(r[2] & 1) == (len(data) >= size)
        return data

    def cyclic(self, outputs: bytes):
        """The ENI's cyclic frame -> ([(datagram, data, wkc)])."""
        grams = []
        for c in self.root.findall("Config/Cyclic/Frame/Cmd"):
            cmd = num(c.findtext("Cmd"))
            adr = struct.pack("<I", num(c.findtext("Addr"))) if c.findtext("Addr") else struct.pack("<HH", num(c.findtext("Adp")), num(c.findtext("Ado")))
            size = num(c.findtext("DataLength"))
            grams.append((cmd, adr, outputs[10:10 + size] if cmd == 11 else bytes(size)))
        return [(g[0], r[1], r[2]) for g, r in zip(grams, self.w.send(*grams))]


class ChipTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with open(ENI, "rb") as f:
            cls.bus = Bus.parse(f.read())

    def wire(self, names=IO):
        w = Wire(self.bus, names)
        self.addCleanup(w.close)
        return w

    def test_choice(self):
        self.assertEqual(line.check(self.bus, IO), "")
        self.assertEqual(line.check(self.bus, IO[2:]), "")
        self.assertIn("Digout is real and comes after buscoupler", line.check(self.bus, ["buscoupler", "DigIn"]))
        self.assertEqual(line.check(self.bus, ["Drive3"] + IO), "")            # drives too (0.10.0)
        self.assertIn("Digout is real and comes after Drive3", line.check(self.bus, ["Drive3", "buscoupler", "DigIn"]))
        self.assertIn("no device", line.check(self.bus, []))
        self.assertIn("not on the bus", line.check(self.bus, ["Pump"]))
        with self.assertRaises(line.LineError):
            line.Plan(self.bus, ["DigIn"])

    def test_addressing(self):
        w = self.wire()
        d, wkc = w.reg(7, 0, 0x130, b"\0\0")                          # all: counted, states merged
        self.assertEqual((d, wkc), (b"\x01\0", 5))
        a, d, wkc, _ = w.send((1, struct.pack("<HH", 0x10000 - 3, 0x130), b"\0\0"))[0]
        self.assertEqual((struct.unpack("<HH", a), wkc), ((2, 0x130), 1))      # every device counts the position up
        self.assertEqual(w.reg(1, -5, 0x130, b"\0\0")[1], 0)          # behind the last one
        for i in range(5):
            self.assertEqual(w.reg(2, -i, 0x10, struct.pack("<H", 1004 + i))[1], 1)
        self.assertEqual(w.reg(4, 1006, 0x10, b"\0\0"), (struct.pack("<H", 1006), 1))
        self.assertEqual(w.reg(4, 1001, 0x10, b"\0\0"), (b"\0\0", 0))     # a real device's address
        self.assertEqual([w.reg(1, -i, 0x110, b"\0\0")[0].hex() for i in (0, 3, 4)], ["315a", "315a", "1156"])     # only the last one ends the line

    def test_read_modify_write(self):
        w = self.wire()
        self.assertEqual(w.reg(3, 0, 0x300, b"\x07"), (b"\0", 3))
        self.assertEqual(w.reg(1, 0, 0x300, b"\0"), (b"\x07", 1))
        self.assertEqual(w.reg(13, 0, 0x300, b"\x01"), (b"\x07", 5))      # the first one reads, the others write it
        self.assertEqual(w.reg(1, -4, 0x300, b"\0"), (b"\x07", 1))
        self.assertEqual(w.reg(5, 0, 0, b"\x55")[0], b"\x55")             # who it is can't be changed
        self.assertEqual(w.reg(1, 0, 0, b"\0")[0], b"\x11")

    def test_bad_frames(self):
        w = self.wire()
        good = b"\xff" * 12 + b"\x88\xa4"
        for body in (b"", b"\x00", struct.pack("<H", 0x1000 | 200) + bytes(20), struct.pack("<H", 0x4000 | 12) + bytes(12), b"\x10\x10"):
            w.frame(good + body)
            self.assertEqual(w.back, 0, body)
        w.frame(b"\xff" * 12 + b"\x08\x00" + bytes(46))                 # another protocol
        self.assertEqual(w.back, 0)
        w.frame(good + struct.pack("<H", 0x1000 | 14) + struct.pack("<BBHHHH", 7, 0, 0, 0x130, 1400, 0) + bytes(4))   # a datagram longer than the frame
        self.assertEqual(w.reg(7, 0, 0x130, b"\0\0")[1], 5)
        import random
        r = random.Random(1)
        for _ in range(20000):                                           # nothing crashes, whatever comes
            n = r.randrange(0, 80)
            w.send((r.randrange(0, 20), bytes(r.choice((0, 1, 6, 8, 9, 255, r.randrange(256))) for _ in range(4)), bytes(r.randrange(256) for _ in range(n))))

    def test_eeprom(self):
        w = self.wire()
        w.reg(2, -4, 0x502, struct.pack("<HI", 0x0100, 0x0A))
        self.assertEqual(w.reg(1, -4, 0x508, bytes(4))[0], struct.pack("<I", 0x242A20))
        self.assertEqual(w.reg(1, -4, 0x502, bytes(2))[0], b"\0\0")
        w.reg(2, -4, 0x502, struct.pack("<HI", 0x0100, 0xFFFFFFFF))
        self.assertEqual(w.reg(1, -4, 0x508, bytes(4))[0], b"\xff" * 4)
        w.reg(2, -4, 0x502, struct.pack("<HI", 0x0201, 8) + b"\1\1")
        self.assertEqual(w.reg(1, -4, 0x502, bytes(2))[0], b"\0\x20")       # not written


@unittest.skipUnless(wasmhost.available(), "wasmtime is not there")
class MasterTest(unittest.TestCase):
    NAMES = IO
    ENI = ENI

    def setUp(self):
        with open(self.ENI, "rb") as f:
            self.bus = Bus.parse(f.read())
        import xml.etree.ElementTree as ET
        self.root = ET.parse(self.ENI).getroot()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for n in self.NAMES:
            if n.startswith("Drive"):                                      # its parameter file, as uploaded on the page
                os.makedirs(os.path.join(self.tmp.name, "devices", n))
                shutil.copy(os.path.join(DATA, "devices", "ctrlX_DRIVE_XCS2_F_H_SoE_", "par.par"), os.path.join(self.tmp.name, "devices", n))
        self.files()
        self.sim = Sim(Recording(os.path.join(DATA, "master.jsonl")), bus=self.bus, data_dir=self.tmp.name, builtin_dir=DATA, app_log=lambda s: None, cache_dir=self.tmp.name, hybrid=self.NAMES)
        self.addCleanup(self.sim.close)
        self.w = Wire(self.bus, self.NAMES, self.sim)
        self.addCleanup(self.w.close)
        # the ENI's positions count from the first real drive; ours hang on the wire alone here
        self.devices = [d for d in self.bus.devices if d.name in self.NAMES]
        for d in self.devices:
            for c in d.xml.findall("InitCmds/InitCmd"):
                if c.findtext("Cmd") in ("1", "2"):
                    c.find("Adp").text = str(-(d.position - self.devices[0].position) & 0xFFFF)
        self.m = Master(self.w, self.root, self.devices)
        self.d = {d.name: d for d in self.devices}

    def files(self):
        pass

    def test_start(self):
        self.m.go("IP")
        self.assertEqual(self.w.line.state, [2] * 5, self.w.lines)
        self.m.go("PS")
        self.assertEqual((self.w.line.state, self.m.sdo_errors), ([4] * 5, []), self.w.lines)
        self.w.cycle()
        self.m.cyclic(bytes(200))
        self.m.go("SO")
        self.assertEqual((self.w.line.state, self.w.lines), ([8] * 5, []))
        self.assertEqual({r.al for r in self.sim.devices.runs if r.device.name in IO}, {8})
        # process data both ways, at the ENI's places
        s, out = self.sim, bytearray(119)
        self.assertEqual(s.set_input("DigIn/Digital Inputs.Digital Inputs_1" if "DigIn/Digital Inputs.Digital Inputs_1" in s.areas["to_devices"]["vars"] else
                                     next(n for n in s.areas["to_devices"]["vars"] if n.startswith("DigIn/")), 1).result, "OK")
        out[76:78], out[78:82] = b"\xa5\x5a", b"\x11\x22\x33\x44"
        self.m.cyclic(bytes(out))
        self.w.cycle()
        r = self.m.cyclic(bytes(out))
        lrd, lwr, brd = r[0], r[1], r[2]
        self.assertEqual((lrd[0], lrd[2]), (10, 3))                       # DigIn, AnalogIn, AnalogOut
        self.assertEqual((lwr[0], lwr[2]), (11, 2))                       # Digout, AnalogOut
        self.assertEqual((brd[1], brd[2]), (b"\x08\0", 5))
        self.assertEqual(r[6][2], 2)                                      # the mailbox states
        self.assertEqual(lrd[1][60:62] != b"\0\0", True)                  # DigIn at byte 70 of the image
        self.assertEqual(bytes(s.images["output"][76:82]), bytes(out[76:82]))
        self.assertTrue(any(v["value"] for v in s.variables("from_devices") if v["name"].startswith("Digout/")))

    def test_outputs_stop(self):
        self.m.go("IP", "PS")
        self.m.cyclic(bytes(200))
        self.m.go("SO")
        for _ in range(50):
            self.m.cyclic(bytes(200))
            self.w.cycle()
            self.w.line.step()
        self.assertEqual(self.w.line.state, [8] * 5)
        self.w.now += 150 * MS
        self.w.cycle()
        self.w.line.step()
        self.assertEqual(self.w.line.state, [8, 8, 0x14, 8, 0x14])        # those with outputs, as real ones
        self.assertEqual(self.w.reg(4, 1008, 0x130, bytes(6))[0], struct.pack("<HHH", 0x14, 0, 0x1B))
        self.assertEqual(self.sim.al[7], 4)
        self.w.reg(5, 1008, 0x120, b"\x08\0")                              # not without the acknowledgement
        self.w.line.step()
        self.assertEqual(self.w.line.state[4], 0x14)
        self.w.reg(5, 1008, 0x120, b"\x14\0")
        self.w.line.step()
        self.w.reg(5, 1008, 0x120, b"\x08\0")
        self.w.line.step()
        self.assertEqual(self.w.reg(4, 1008, 0x130, bytes(6))[0], struct.pack("<HHH", 8, 0, 0))

    def test_states_refused(self):
        self.m.go("IP")
        for value, code in ((8, line.INVALID_CHANGE), (3, line.NO_BOOT), (7, line.UNKNOWN_STATE), (4, line.BAD_OUTPUTS)):
            self.w.reg(5, 1008, 0x120, struct.pack("<H", value | 0x10))
            self.w.line.step()
            self.assertEqual(struct.unpack("<HHH", self.w.reg(4, 1008, 0x130, bytes(6))[0])[::2], (0x12, code))
        self.w.reg(5, 1008, 0x120, b"\x11\0")
        self.w.line.step()
        self.assertEqual(self.w.line.state[4], 1)
        self.assertEqual(self.sim.al[7], 1)

    def test_small_dictionary(self):
        d = self.d["AnalogOut"]
        self.m.go("IP", "PS")
        self.assertEqual(self.m.upload(d, 0x1018, 2), struct.pack("<I", 0x242A20))
        self.assertEqual(self.m.upload(d, 0x1C12, 1), b"\x00\x16")
        self.assertEqual(self.m.upload(d, 0x1C13, 0, 0x10), bytes.fromhex("0300001A011A021A"))
        self.assertEqual(self.m.upload(d, 0x1234, 0), 0x06020000)
        self.assertEqual(self.m.upload(d, 0x1018, 9), 0x06090011)
        self.assertEqual(self.m.mailbox(d, 4, b"\1\0\0\0")[0], 0)           # FoE: refused

    def test_repeat_and_twice(self):
        d = self.d["AnalogOut"]
        self.m.go("IP")
        r = self.m.sdo(d, b"\x40\x18\x10\x01" + bytes(4))
        self.w.reg(5, d.phys_addr, 0x80E, b"\x03")                         # the answer got lost: once more
        self.assertEqual(self.w.reg(4, d.phys_addr, 0x80F, b"\0")[0], b"\x02")
        self.assertEqual(self.m.answer(d), (3, r))
        self.m.count -= 1                                                  # the request got lost on its way back: sent again
        with self.assertRaisesRegex(AssertionError, "no answer"):
            self.m.sdo(d, b"\x40\x18\x10\x01" + bytes(4))
        box = bytes(128)
        self.assertEqual(self.w.reg(5, d.phys_addr, 0x1000, box)[1], 1)
        self.assertEqual(self.w.reg(5, d.phys_addr, 0x1000, box)[1], 0)     # full


class DriveTest(MasterTest):
    """Two SoE servo drives in front of the I/O devices: parameters, the line's time, and an axis that follows."""
    NAMES = ["Drive2Sim", "Drive3"] + IO
    # only what is different with drives: the rest of MasterTest counts five devices
    test_outputs_stop = test_states_refused = test_small_dictionary = test_repeat_and_twice = test_eeprom = None

    def up(self):
        self.m.go("IP", "PS")
        self.m.cyclic(bytes(200))
        self.m.go("SO")

    def test_start(self):
        self.up()
        self.assertEqual((self.w.line.state, self.w.lines, self.m.sdo_errors, self.m.soe_writes), ([8] * 7, [], [], 24))

    def test_parameters(self):
        d = self.d["Drive2Sim"]
        self.m.go("IP")
        self.assertEqual(self.m.soe(d, 1, 32, 0x40), bytes.fromhex("02402000") + b"\x05\x03")
        self.assertEqual(self.m.soe(d, 3, 36, 0x40, struct.pack("<i", 1234))[:4], bytes.fromhex("04402400"))
        self.assertEqual(self.m.soe(d, 1, 36, 0x40)[4:], struct.pack("<i", 1234))
        both = self.m.soe(d, 1, 36, 0x46)                                  # name, attribute, value in one answer
        n = struct.unpack_from("<H", both, 4)[0]
        self.assertEqual((both[8:8 + n], both[8 + n + 4:]), (b"Target velocity", struct.pack("<i", 1234)))
        for idn, elements, code in ((39999, 0x40, 0x1001), (17, 0x08, 0x4001), (17, 0x20, 0x6001), (17, 0x00, 0x1009)):
            r = self.m.soe(d, 1, idn, elements)
            self.assertEqual((r[0] & 0x17, struct.unpack_from("<H", r, 4)[0]), (0x12, code), idn)
        self.assertEqual(self.m.soe(d, 1, 32, 0x40, drive=1)[0] & 0x10, 0x10)      # one axis only
        r = self.m.soe(d, 1, 17, 0x40)                                      # the list of all parameters comes in parts
        data, parts = r[4:], 1
        while r[0] & 8:
            left, r = struct.unpack_from("<H", r, 2)[0], self.m.answer(d)[1]
            data, parts = data + r[4:], parts + 1
            self.assertEqual(struct.unpack_from("<H", r, 2)[0], left - 1 if r[0] & 8 else 17)
        self.assertGreater(parts, 2)
        self.assertEqual(len(data), 4 + struct.unpack_from("<H", data)[0])
        # a write in two parts: no answer before the last one
        sm, box = line.sync_managers(d)[0], lambda b, i: (struct.pack("<HHBB", len(b), 0, 0, 5 | i << 4) + b).ljust(1024, b"\0")
        self.w.reg(5, d.phys_addr, sm[0], box(struct.pack("<BBH", 3 | 8, 0x40, 1) + b"\x10\x27", 6))
        self.w.line.step()
        self.w.line.step()
        self.assertEqual(self.w.reg(4, d.phys_addr, 0x80D, b"\0")[0][0] & 8, 0)
        self.m.count = 0
        self.assertEqual(self.m.soe(d, 3, 36, 0x40, b"\0\0")[0], 4)
        self.assertEqual(self.m.soe(d, 1, 36, 0x40)[4:], struct.pack("<i", 10000))

    def test_network_address(self):
        d = self.d["Drive3"]
        self.m.go("IP")
        data = bytes.fromhex(d.xml.findtext("Mailbox/EoE/InitCmds/InitCmd/Data"))
        self.assertEqual(self.m.mailbox(d, 2, data), (2, b"\x03\0\0\0"))
        with self.assertRaisesRegex(AssertionError, "no answer"):
            self.m.mailbox(d, 2, b"\0\1\0\0" + bytes(60))                  # an Ethernet frame

    def test_the_lines_time(self):
        w, (a, b) = self.w, (self.d["Drive2Sim"].phys_addr, self.d["Drive3"].phys_addr)
        self.m.go("IP")
        self.assertEqual(w.reg(4, a, 8, b"\0\0")[0], b"\x0c\0")               # with DC, 64 bit; the I/O without
        self.assertEqual(w.reg(4, self.d["DigIn"].phys_addr, 8, b"\0\0")[0], b"\0\0")
        # the delay measurement: every chip latches the frame on its way there and back
        self.assertEqual(w.reg(8, 0, 0x900, bytes(4))[1], 7)
        there = [struct.unpack("<II", w.reg(4, x, 0x900, bytes(8))[0]) for x in (a, b)]
        self.assertTrue(there[0][0] < there[1][0] < there[1][1] < there[0][1], there)
        # a real drive in front sent its time (ARMW with a position that is not ours)
        ref = 846123456789012345
        self.assertEqual(w.reg(13, 5, 0x910, struct.pack("<Q", ref))[1], 7)
        now = [struct.unpack("<Q", w.reg(4, x, 0x910, bytes(8))[0])[0] for x in (a, b)]
        self.assertEqual(now, [ref + MS, ref + 2 * MS])                    # counts on by itself
        self.assertEqual(w.reg(4, a, 0x92C, bytes(4))[0], bytes(4))        # in step, says the chip
        w.reg(5, a, 0x92C, b"\5\5\5\5")
        self.assertEqual(w.reg(4, a, 0x92C, bytes(4))[0], bytes(4))
        w.reg(5, a, 0x9A0, struct.pack("<II", 4 * MS, 0))                  # SYNC0 every 4 ms from a start time on
        w.reg(5, a, 0x990, struct.pack("<Q", ref))
        w.reg(5, a, 0x980, b"\0\3")
        t = struct.unpack("<Q", w.reg(4, a, 0x990, bytes(8))[0])[0]
        self.assertEqual((t - ref) % (4 * MS), 0)
        self.assertGreater(t, ref + 4 * MS)
        # ours is the first one with a clock: its own time goes out, and on to the next
        w.reg(8, 0, 0x910, bytes(32))
        t1 = struct.unpack("<Q", w.reg(13, 0, 0x910, bytes(8))[0])[0]
        t2 = struct.unpack("<Q", w.reg(4, b, 0x910, bytes(8))[0])[0]
        self.assertEqual(t2 - t1, MS)

    def test_the_drive_follows(self):
        self.up()
        var = lambda area, n: next(v for v in self.sim.variables(area) if v["name"] == "Drive2Sim/" + n)["value"]
        out, where = bytearray(200), self.sim.areas["output"]["vars"]
        from app import shm
        def put(n, v):
            image = bytearray(len(self.sim.images["output"]))
            image[:] = self.sim.images["output"]
            shm.put(image, where["Drive2Sim/" + n], v)
            out[:len(image)] = image
        def run(n):
            for _ in range(n):
                self.m.cyclic(bytes(out))
                self.w.cycle()
                self.w.line.step()
        run(5)
        at = var("input", "AT.Position_Controller_Position_actual_value")
        put("MDT.Cyclic_Position_control_Command_value", at)
        run(5)
        for toggle in range(400):                                          # drive on, enable, no halt; the toggle bit moves
            put("MDT.Servodrive_profile_Control_word", 0xE000 | (toggle & 1) << 10)
            run(1)
        status = var("input", "AT.Servodrive_profile_Status_word")
        self.assertEqual(status >> 14 & 3, 3, hex(status))                 # in control
        for i in range(1, 101):
            put("MDT.Cyclic_Position_control_Command_value", at + 10 * i)
            run(1)
        run(200)
        self.assertAlmostEqual(var("input", "AT.Position_Controller_Position_actual_value"), at + 1000, delta=20)
        self.assertEqual(self.w.line.state, [8] * 7)
        # and what the master gets: every device takes part, the actual values are in the frame
        _, data, wkc = next(g for g in self.m.cyclic(bytes(out)) if g[0] == 10)
        self.assertEqual(wkc, 5)                                           # 6 in the ENI, one of them the real drive's
        image = bytes(self.sim.images["input"])
        for d in (self.d["Drive2Sim"], self.d["Drive3"]):
            at, n = d.pd_in[0] // 8, d.pd_in[1] // 8
            self.assertEqual(data[at - 10:at - 10 + n], image[at:at + n])
            self.assertTrue(any(image[at:at + n]))


class CoeDriveTest(MasterTest):
    """A CoE servo drive with two axes (Elmo Titanium) behind real devices, with the start-up commands of the recorded bus."""
    NAMES = ["Titan_01280002", "XB_EC_12_2", "XI190202", "XI422202", "XI522001", "XI112108"]
    ENI = os.path.join(SRC, "recordings", "x3-22-1209", "master-22.xml")
    test_outputs_stop = test_states_refused = test_small_dictionary = test_repeat_and_twice = test_eeprom = None

    def files(self):
        from app import coe
        from tests.test_cia402 import drive_esi
        d = next(d for d in self.bus.devices if d.name == self.NAMES[0])
        os.makedirs(os.path.join(self.tmp.name, "devices", d.name))
        with open(os.path.join(self.tmp.name, "devices", d.name, "coe.json"), "wb") as f:
            whole = coe.from_esi(drive_esi(d.identity), d.identity, "drive.xml")
            lists = [{"index": i, "name": n, "object": "array", "type": t, "entries": [
                {"sub": k, "name": f"SubIndex {k:03}", "type": "USINT" if k == 0 else kind, "bits": 8 if k == 0 else bits, "access": "rw", "value": 0} for k in range(4)]}
                for i, n, t, kind, bits in (("0x1C12", "Outputs assignment", "0x0006", "UINT", 16), ("0x1C13", "Inputs assignment", "0x0006", "UINT", 16),
                                            ("0xF030", "Configured module list", "0x0007", "UDINT", 32))]       # as in the drive's real ESI
            whole["objects"] = [o for o in whole["objects"] if o["index"] not in ("0x1C12", "0x1C13", "0xF030")] + lists
            f.write(coe.dump(whole))

    def up(self):
        self.m.go("IP", "PS")
        self.m.cyclic(bytes(200))
        self.m.go("SO")

    def test_start(self):
        self.up()
        self.assertEqual((self.w.line.state, self.w.lines, self.m.sdo_errors), ([8] * 6, [], []))

    def test_pdos_of_plugged_modules(self):
        """Not in the ESI's dictionary, only in the ENI: a master writes them at start-up and may read them."""
        d = self.d[self.NAMES[0]]
        self.m.go("IP")
        self.assertEqual(self.m.upload(d, 0x1600, 0), b"\x02")
        self.assertEqual(self.m.upload(d, 0x1600, 1), struct.pack("<I", 0x60400010))
        self.assertEqual(self.m.upload(d, 0x1600, 0, whole=0x10), b"\x02\0" + struct.pack("<II", 0x60400010, 0x607A0020))
        self.assertEqual(self.m.upload(d, 0x2FFF, 0), 0x06020000)                  # others are still refused
        self.m.go("PS")
        self.assertEqual((self.m.sdo_errors, self.m.upload(d, 0x1A10, 2)), ([], struct.pack("<I", 0x68640020)))

    def test_both_axes_move(self):
        d, w = self.d[self.NAMES[0]], self.w
        self.up()
        sms, places = line.sync_managers(d), {}
        for side in ("input", "output"):
            base = (d.pd_in if side == "input" else d.pd_out)[0]
            for n, v in self.sim.areas[side]["vars"].items():
                if n.startswith(d.name + "/") and n.rsplit(".", 1)[-1] in ("Controlword", "Target_position", "Statusword", "Position_actual_value"):
                    places[n.split("/")[1][4], n.rsplit(".", 1)[-1]] = (v["bitoffset"] - base) // 8
        out = bytearray(sms[2][1])

        def cycle(control, targets):
            for axis, t in zip("12", targets):
                struct.pack_into("<H", out, places[axis, "Controlword"], control)
                struct.pack_into("<i", out, places[axis, "Target_position"], t)
            self.assertEqual(w.reg(5, d.phys_addr, sms[2][0], bytes(out))[1], 1)
            w.cycle()
            r, wkc = w.reg(4, d.phys_addr, sms[3][0], bytes(sms[3][1]))
            self.assertEqual(wkc, 1)
            return [(struct.unpack_from("<H", r, places[a, "Statusword"])[0] & 0x6F, struct.unpack_from("<i", r, places[a, "Position_actual_value"])[0]) for a in "12"]
        self.assertEqual([cycle(c, (0, 0))[0][0] for c in (6, 7, 15)], [0x21, 0x23, 0x27])
        for i in range(1, 11):
            got = cycle(15, (i * 100, i * -50))
        self.assertEqual(got, [(0x27, 1000), (0x27, -500)])
        self.assertEqual(self.m.upload(d, 0x6064, 0), struct.pack("<i", 1000))     # over the mailbox at the same time


class MailboxTest(unittest.TestCase):
    """Long objects and lists, against a stand-in for the module."""

    def setUp(self):
        with open(ENI, "rb") as f:
            d = Bus.parse(f.read()).devices[7]
        self.store = {}

        def ask(protocol, node, op, req):
            if node == "object_dictionary_list":
                return {"response": {"indices": list(range(0x1000, 0x1000 + 300))}} if req["listType"] == "all" else {"response": {"indices": [300, 0, 0, 0, 0]}}
            if node != "sdo":
                return {"response": {"data": [0, 0x10, 7, 0, 0, 7] + list(b"name")}} if req["objectIndex"] == 0x1000 else {"error": "Ecat SDO: Object does not exist in the object dictionary"}
            key = (req["objectIndex"], req["subIndex"], "flags" in req)
            if op == "write":
                self.store[key] = bytes(req["data"])
                return {"response": {}}
            return {"response": {"data": list(self.store[key])}} if key in self.store else {"error": "Ecat SDO: Attempt to read a write only object"}
        self.box = line.Mailbox(d, ask, 128)
        self.n = 0

    def ask(self, service, body):
        self.n = self.n % 7 + 1
        m = struct.pack("<HHBBH", len(body) + 2, 0, 0, 3 | self.n << 4, service << 12) + body
        out = self.box.handle(m.ljust(128, b"\0"))
        for r in out:
            self.assertLessEqual(len(r), 128)
        return [r[6:] for r in out]

    def test_long_write_and_read(self):
        for size in (1, 4, 5, 112, 113, 119, 120, 500):
            data = bytes((i * 7 + size) & 255 for i in range(size))
            r, = self.ask(2, b"\x21\x00\x30\x05" + struct.pack("<I", size) + data[:112])
            self.assertEqual(r[2], 0x60)
            at, toggle = 112, 0
            while at < size:
                part = data[at:at + 119]
                at += len(part)
                r, = self.ask(2, bytes([toggle | (7 - len(part) << 1 if len(part) < 7 else 0) | (at >= size)]) + part.ljust(7, b"\0"))
                self.assertEqual(r[2], 0x20 | toggle)
                toggle ^= 0x10
            self.assertEqual(self.store[(0x3000, 5, False)], data)
            r, = self.ask(2, b"\x40\x00\x30\x05" + bytes(4))
            if size <= 4:
                self.assertEqual(r[6:10 - (r[2] >> 2 & 3)], data)
                continue
            got, toggle = r[10:], 0
            self.assertEqual(struct.unpack_from("<I", r, 6)[0], size)
            while len(got) < size:
                r, = self.ask(2, bytes([0x60 | toggle]) + bytes(7))
                self.assertEqual(r[2] & 0x10, toggle)
                got += r[3:10 - (r[2] >> 1 & 7)] if len(r) == 10 else r[3:]
                toggle ^= 0x10
            self.assertEqual(got, data)

    def test_errors(self):
        self.assertEqual(self.ask(2, b"\x40\x01\x30\x00" + bytes(4))[0][2:], b"\x80\x01\x30\x00" + struct.pack("<I", 0x06010001))
        self.assertEqual(self.ask(2, b"\x60" + bytes(7))[0][2], 0x80)            # nothing to go on with
        self.assertEqual(self.ask(2, b"\x00" + bytes(7))[0][2], 0x80)
        self.assertEqual(self.box.handle(b"\x01"), [])
        self.assertEqual(self.box.handle(struct.pack("<HHBB", 500, 0, 0, 0x13) + bytes(10))[0][6:], struct.pack("<HH", 1, 8))

    def test_information(self):
        r = self.ask(8, b"\x01\0\0\0" + struct.pack("<H", 1))
        self.assertGreater(len(r), 5)
        self.assertEqual([struct.unpack_from("<H", x, 4)[0] for x in r], list(range(len(r) - 1, -1, -1)))
        self.assertEqual([x[2] for x in r], [0x82] * (len(r) - 1) + [2])
        data = b"".join(x[6:] for x in r)
        self.assertEqual(struct.unpack("<301H", data), (1,) + tuple(range(0x1000, 0x1000 + 300)))
        self.assertEqual(self.ask(8, b"\x03\0\0\0\x00\x10")[0][2:], b"\x04\0\0\0\x00\x10\x07\0\0\x07name")
        self.assertEqual(self.ask(8, b"\x03\0\0\0\x01\x10")[0][2:], b"\x07\0\0\0" + struct.pack("<I", 0x06020000))


if __name__ == "__main__":
    unittest.main()
