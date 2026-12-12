# SPDX-License-Identifier: MIT

"""S/IP: the soe-servo module's own TCP port, through the core's sockets (app/devnet.py).

The expected answers marked REAL were read from the XCS2 at .22 on 2026-12-11 (ReadEverything, through DRIVE Connect)."""

import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest

import app
from app import devnet, shm
from app.core import Core
from app.fake import FakeBus
from app.sim import Sim
from tests.test_app import DATA, REC, ROOT, SOE, default_bus, soe_req

DEV = "ctrlX_DRIVE_XCS2_F_H_SoE_"
P = 0x8000


def s(num, si=0, se=0):
    return num | si << 24 | se << 16


class Client:
    """A minimal S/IP client."""

    def __init__(self, address):
        self.c = socket.create_connection(address, timeout=5)
        self.tid = 0

    def rx(self, n):
        b = b""
        while len(b) < n:
            d = self.c.recv(n - len(b))
            if not d:
                raise ConnectionError("closed")
            b += d
        return b

    def ask(self, kind, body=b"", split=0):
        self.tid += 1
        msg = struct.pack("<II", self.tid, kind) + body
        if split:
            for i in range(0, len(msg), split):
                self.c.sendall(msg[i:i + split])
                time.sleep(0.005)
        else:
            self.c.sendall(msg)
        return self.answer()

    def answer(self):
        tid, kind = struct.unpack("<II", self.rx(8))
        assert tid == self.tid, (tid, self.tid)
        if kind == 67:
            return (kind,) + struct.unpack("<HI", self.rx(6))
        return (kind,)

    def connect(self):
        r = self.ask(63, struct.pack("<III", 1, 2000, 10000))
        head = struct.unpack("<4I", self.rx(16))
        return r[0], head[:3], list(struct.unpack(f"<{head[3]}I", self.rx(4 * head[3])))

    def data(self, idn, split=0):
        r = self.ask(71, struct.pack("<HHI", 0, 0, idn), split)
        if r[0] != 72:
            return r
        attr, n = struct.unpack("<II", self.rx(8))
        return attr, self.rx(n)

    def everything(self, idn):
        r = self.ask(69, struct.pack("<HHI", 0, 0, idn))
        if r[0] != 70:
            return r
        v, state, nn, attr, un, mn, mx, maxlist, dn = struct.unpack("<HHHIH8s8sII", self.rx(36))
        return {"valid": v, "state": state, "attr": attr, "min": mn, "max": mx, "maxlist": maxlist,
                "name": self.rx(nn).decode(), "unit": self.rx(un).decode(), "data": self.rx(dn)}

    def state(self, idn):
        r = self.ask(87, struct.pack("<HHI", 0, 0, idn))
        return struct.unpack("<H", self.rx(2))[0] if r[0] == 88 else r

    def write(self, idn, data):
        return self.ask(83, struct.pack("<HHII", 0, 0, idn, len(data)) + data)

    def close(self):
        self.c.close()


class SipTest(unittest.TestCase):

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        self.log = []
        self.sim = Sim(REC, bus=default_bus(), builtin_dir=os.path.join(ROOT, "app", "data"), app_log=self.log.append,
                       cache_dir=self.cache.name)
        self.run_ = self.sim.devices.runs[0]
        self.assertEqual((self.run_.status, self.run_.error), ("running", ""))
        self.run_.pkg.ports = [0]                       # any free port: the app may be running here
        self.sim.devices.listen(self.sim.lock)
        self.port = self.run_.net[0]
        self.address = (self.port.address, self.port.port)
        self.c = Client(self.address)

    def tearDown(self):
        self.c.close()
        self.sim.close()
        self.cache.cleanup()

    def put(self, name, value):
        shm.put(self.sim.images["output"], self.sim.areas["output"]["vars"][f"{DEV}/MDT.{name}"], value)

    def get(self, name):
        return shm.get(self.sim.images["input"], self.sim.areas["input"]["vars"][f"{DEV}/AT.{name}"])

    def test_connect_ping(self):
        kind, head, services = self.c.connect()
        self.assertEqual((kind, head), (64, (1, 2000, 10000)))
        self.assertEqual(services, [63, 65, 69, 71, 73, 83, 87])
        self.assertEqual(self.c.ask(65), (66,))
        self.assertEqual(self.address[0], "127.0.1.1")

    def test_formats_as_the_real_drive_sends_them(self):
        z = bytes(8)
        real = {   # REAL: attribute, valid elements, data (start), data length, maximum list length, min, max
            s(11): (0x70010001, 0x47, None, 2, 0, z, z),
            s(99): (0x90001, 0x47, "0000", 2, 0, z, z),
            s(1): (0x60110001, 0x7F, "a00f", 2, 0, bytes.fromhex("7d00") + bytes(6), bytes.fromhex("007d") + bytes(6)),
            s(46): (0x60210001, 0x77, "faff", 2, 0, bytes.fromhex("f6ff") + bytes(6), z),
            s(301): (0x520001, 0x47, "00000000", 4, 0, z, z),                       # an IDN: 4 bytes
            s(36): (0x3220001, 0x7F, "00000000", 4, 0, bytes.fromhex("407393fa") + bytes(4), bytes.fromhex("c08c6c05") + bytes(4)),
            s(1020): (0x140001, 0x47, "ac1ffe01", 4, 4, z, z),                      # lists: no length in the data
            s(1019): (0x70340001, 0x47, "026034fe03e9", 6, 6, z, z),
            s(30): (0x70440001, 0x47, b"FWA-XD1-AXS-V-0610N-NN-00".hex(), 25, 56, z, z),
            s(16): (0x60560001, 0x47, "900000008201000017020000", 24, 60, z, z),    # an IDN list
            s(292): (0x70350001, 0x47, "000001000181020002810300", 38, 166, z, z),
            s(50): (0x4220001, 0x7F, "806967ff", 4, 0, bytes.fromhex("00d68aea") + bytes(4), bytes.fromhex("002a7515") + bytes(4)),
            s(1300, 0, 4): (0x70440001, 0x47, b"XCS2-W0007FBN-01NETT0NNNN-S0610N2NNNN0NN".hex(), 40, 56, z, z),
            s(1300, 0, 5): (0x70440001, 0x47, b"XCS".hex(), 3, 56, z, z),
            s(1300, 0, 9): (0x70440001, 0x47, b"FWA-XD1-AXS-V-0610N-NN-00".hex(), 25, 56, z, z),
            s(1300, 20, 4): (0x70440001, 0x47, b"MS2S02-A0BYN-IMHG0-NNDNN-NN".hex(), 27, 56, z, z),
            s(1302, 0, 3): (0x440001, 0x47, b"MyTestDrive".hex(), 11, 40, z, z),
        }
        for idn, (attr, valid, data, length, maxlist, mn, mx) in real.items():
            with self.subTest(idn=hex(idn)):
                e = self.c.everything(idn)
                self.assertEqual((hex(e["attr"]), hex(e["valid"]), len(e["data"]), e["maxlist"], e["min"], e["max"]),
                                 (hex(attr), hex(valid), length, maxlist, mn, mx))
                if data is not None:
                    self.assertTrue(e["data"].hex().startswith(data), e["data"].hex())
                self.assertEqual(self.c.data(idn), (attr, e["data"]))
        self.assertEqual(self.c.everything(s(51))["name"], "Encoder actual values ENC_1: Position")
        for idn, unit in ((91, "mm/min"), (1, "µs"), (42, "mm/s²"), (201, "°C"), (P | 513, "Ω")):   # REAL (UTF-8)
            self.assertEqual(self.c.everything(idn)["unit"].strip("+ "), unit)
        self.assertEqual(self.c.ask(73, struct.pack("<HHI", 0, 0, 91)), (74,))
        v, nn, attr, un = struct.unpack("<HHIH", self.c.rx(10))
        self.c.rx(20)
        self.assertEqual((v, self.c.rx(nn + un)[-6:]), (0x3E, b"mm/min"))

    def test_limits_of_bit_values_and_lists(self):
        """REAL: DRIVE Connect's export of the XCS2 shows them (S-0-0043 0b0000 to 0b0111, S-0-0328 0 to 31)."""
        for idn, low, high in ((43, 0, 7), (55, 0, 31), (328, 0, 31)):
            e = self.c.everything(s(idn))
            self.assertEqual((e["valid"] & 0x30, e["min"], e["max"]), (0x30, low.to_bytes(8, "little"), high.to_bytes(8, "little")), idn)

    def test_units_of_a_utf8_par(self):
        """Newer .par files (seen with AXS-V-0612) are UTF-8: their texts must pass unchanged."""
        with open(os.path.join(ROOT, "app", "data", "devices", DEV, "par.par"), "rb") as f:
            par = f.read()
        for old, new in ((b"\xe6", "µ"), (b"\xfd", "²"), (b"\xf8", "°"), (b"\xaa", "Ω")):
            par = par.replace(old, new.encode())
        par.decode()
        with tempfile.TemporaryDirectory() as data:
            os.makedirs(os.path.join(data, "devices", DEV))
            with open(os.path.join(data, "devices", DEV, "par.par"), "wb") as f:
                f.write(par)
            sim = Sim(REC, bus=default_bus(), data_dir=data, builtin_dir=os.path.join(ROOT, "app", "data"),
                      app_log=self.log.append, cache_dir=self.cache.name)
            try:
                run = sim.devices.runs[0]
                self.assertTrue(run.data_files["par"].startswith(data))
                run.pkg.ports = [0]
                sim.devices.listen(sim.lock)
                c = Client((run.net[0].address, run.net[0].port))
                for idn, unit in ((1, "µs"), (42, "mm/s²"), (201, "°C"), (91, "mm/min")):
                    self.assertEqual(c.everything(idn)["unit"].strip(), unit)
                c.close()
            finally:
                sim.close()

    def test_parameter_list_has_every_parameter(self):
        attr, data = self.c.data(s(17))
        self.assertEqual(attr, 0x70560001)                                          # REAL
        idns = struct.unpack(f"<{len(data) // 4}I", data)
        self.assertEqual(len(idns), len(set(idns)))
        self.assertTrue({51, 386, P | 115, s(1300, 0, 12), s(1302, 0, 3)} <= set(idns))
        for i in idns:
            r = self.c.data(i)
            self.assertIn(r[0] == 67 and r[2] or 0, (0, 0x7001), hex(i))            # known; some have no value

    def test_not_there(self):
        for idn in (s(9999 & 0xFFF), P | s(1054, 0, 1), P | s(3231)):               # REAL: 0x1001 for the P ones
            self.assertEqual(self.c.data(idn), (67, 4, 0x1001), hex(idn))

    def test_live_values(self):
        pos = self.get("Position_Controller_Position_actual_value")
        self.sim.cycle()
        self.assertEqual(struct.unpack("<i", self.c.data(s(51))[1])[0], pos)        # nothing commanded: stands still
        self.assertEqual(self.c.data(s(390))[1].hex(), "12000ac0")
        self.put("Servodrive_profile_Control_word", 0xE000)
        self.put("Cyclic_Position_control_Command_value", -123456)
        self.put("Target_velocity", 5000)
        self.sim.cycle()
        for idn, want in ((51, -123456), (386, -123456), (47, -123456), (40, 5000), (36, 5000), (189, 0)):
            self.assertEqual(struct.unpack("<i", self.c.data(s(idn))[1])[0], want, idn)
        self.assertEqual(self.c.data(s(390))[1].hex(), "02010ac0")
        self.assertEqual(self.c.data(s(95))[1], b"A0102 Position mode, encoder 1")
        self.assertEqual(struct.unpack("<H", self.c.data(s(135))[1])[0], self.get("Servodrive_profile_Status_word"))
        # the same value over SoE, in SoE's form
        self.assertEqual(bytes(self.sim.read(SOE, soe_req(51)).value["response"]["data"]), struct.pack("<i", -123456))
        t = bytes(self.sim.read(SOE, soe_req(95)).value["response"]["data"])
        self.assertEqual((struct.unpack("<HH", t[:4]), t[4:]), ((30, 100), b"A0102 Position mode, encoder 1"))
        self.put("Servodrive_profile_Control_word", 0)
        self.put("Cyclic_Position_control_Command_value", 0)
        self.sim.cycle()
        self.assertEqual(struct.unpack("<i", self.c.data(s(51))[1])[0], -123456)    # stays where it stopped

    def test_write(self):
        self.assertEqual(self.c.write(s(91), bytes.fromhex("50d41200")), (84,))     # as DRIVE Connect sent it
        self.assertEqual(self.c.data(s(91))[1].hex(), "50d41200")
        self.assertEqual(self.sim.read(SOE, soe_req(91)).value["response"]["data"], list(bytes.fromhex("50d41200")))
        for idn, data, code in ((91, b"\x01\x00", 0x7002), (91, bytes(8), 0x7003), (390, bytes(4), 0x7004),
                                (36, struct.pack("<i", -2000000000), 0x7006), (91, struct.pack("<i", 2000000000), 0x7007),
                                (4000, bytes(2), 0x1001), (s(1300, 0, 12), b"X", 0x7004), (301, b"\0\0\x01\0", 0x7008)):
            self.assertEqual(self.c.write(s(idn), data), (67, 4, code), idn)
        self.assertEqual(self.c.data(s(91))[1].hex(), "50d41200")
        # an IDN, an IDN list and a text: SoE keeps its own form
        self.assertEqual(self.c.write(s(301), struct.pack("<I", P | 115)), (84,))
        self.assertEqual(self.sim.read(SOE, soe_req(301)).value["response"]["data"], [115, 0x80])
        self.assertEqual(self.c.write(s(26), struct.pack("<2I", 51, 40)), (84,))
        self.assertEqual(self.c.data(s(26))[1], struct.pack("<2I", 51, 40))
        self.assertEqual(self.sim.read(SOE, soe_req(26)).value["response"]["data"], [4, 0, 32, 0, 51, 0, 40, 0])
        self.assertEqual(self.c.write(s(1302, 0, 3), b"Axis 1"), (84,))
        self.assertEqual(self.c.data(s(1302, 0, 3))[1], b"Axis 1")

    def test_command(self):
        self.assertEqual(self.c.state(s(99)), 0)
        self.assertEqual(self.c.write(s(99), b"\x03\x00"), (84,))
        self.assertEqual(self.c.state(s(99)), 7)
        time.sleep(0.15)
        self.assertEqual(self.c.state(s(99)), 3)
        self.assertEqual(self.c.write(s(99), b"\x00\x00"), (84,))
        self.assertEqual(self.c.state(s(99)), 0)

    def test_stream(self):
        self.assertEqual(self.c.data(s(91), split=3)[0], 0x3120001)                 # a request in pieces
        ask = b"".join(struct.pack("<IIHHI", 100 + i, 71, 0, 0, 11) for i in range(3))
        self.c.c.sendall(ask)                                                       # three requests in one piece
        for i in range(3):
            self.assertEqual(struct.unpack("<IIII", self.c.rx(16)), (100 + i, 72, 0x70010001, 2))
            self.c.rx(2)
        self.assertEqual(self.c.ask(109, bytes(20)), (67, 3, 0))                    # unknown message type
        self.assertEqual(self.c.ask(83, struct.pack("<HHII", 0, 0, 91, 1 << 30)), (67, 6, 0))
        self.assertEqual(self.c.ask(65), (66,))                                     # and it goes on

    def test_state_and_connection_file(self):
        self.c.ask(65)
        st = self.sim.devices.device_state(0)
        self.assertEqual((st["sip"]["connections"], st["sip"]["requests"]), (1, 1))
        f = st["files"][0]
        self.assertEqual(f["name"], "ecat-sim-1001-ctrlX_DRIVE_XCS2_F_H_SoE.json")
        self.assertEqual(json.loads(f["text"]), [{"driver": "SIP", "properties": {
            "serial": "XCS-SIM0000001001", "hw": "XCS2-W0007", "fw": "AXS-V-0610", "family": "ctrlXDRIVE",
            "ifc": "lo", "ip": "127.0.1.1", "mac": "02:00:00:00:03:e9"}}])
        self.assertEqual(self.c.data(s(1300, 0, 12))[1], b"SIM0000001001")          # not the real drive's number
        self.run_.inst.settings({"serial": "TEST-7"})
        self.assertEqual(self.c.data(s(1300, 0, 12))[1], b"TEST-7")
        with self.assertRaises(Exception):
            self.run_.inst.settings({"serial": 'a"b'})
        self.assertEqual(self.run_.info()["net"][0]["connections"], 1)

    def test_while_the_bus_runs(self):
        stop = threading.Event()

        def bus():
            while not stop.is_set():
                self.sim.cycle()
                time.sleep(0.0005)
        t = threading.Thread(target=bus)
        t.start()
        others = [Client(self.address) for _ in range(3)]
        try:
            for i in range(300):
                for c in others:
                    self.assertEqual(c.data(s(30))[1], b"FWA-XD1-AXS-V-0610N-NN-00")
        finally:
            stop.set()
            t.join()
            [c.close() for c in others]
        self.assertEqual((self.run_.status, self.run_.inst.errors), ("running", 0))

    def test_cycle_budget(self):
        self.put("Servodrive_profile_Control_word", 0xE000)
        self.sim.devices.loop.native = None                                         # the Python loop leaves the fuel readable
        self.sim.cycle()
        used = self.run_.pkg.cycle_fuel - self.run_.inst.store.get_fuel()
        self.assertLess(used, self.run_.pkg.cycle_fuel // 2, used)

    def test_close_and_open_again(self):
        self.c.connect()
        self.sim.devices.close()
        with self.assertRaises((ConnectionError, OSError)):
            self.c.ask(65)
        with self.assertRaises(OSError):
            socket.create_connection(self.address, timeout=1)
        again = devnet.Port(self.run_, *self.address, self.sim.lock, self.log.append)
        self.assertEqual(again.info()["status"], "listening", again.error)          # at once, no TIME_WAIT trouble
        twice = devnet.Port(self.run_, *self.address, self.sim.lock, self.log.append)
        self.assertIn("in use", twice.error)
        twice.close()
        again.close()


class DevnetTest(unittest.TestCase):

    def test_addresses(self):
        ips = [devnet.device_ip(p) for p in range(1000)]
        self.assertEqual(len(set(ips)), 1000)
        self.assertTrue(all(i.startswith("127.0.") and max(map(int, i.split("."))) < 255 for i in ips))

    def test_ports(self):
        self.assertEqual(devnet.ports({}), [])
        self.assertEqual(devnet.ports({"tcp": [35021]}), [35021])
        for bad in ([80], ["35021"], [True], 35021, [2000] * 5, [70000]):
            with self.assertRaises(ValueError):
                devnet.ports({"tcp": bad})

    def test_core_listens_and_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            core = Core(os.path.join(d, "activeConfiguration", app.NAME), FakeBus(), DATA, os.path.join(d, "logs"), log=lambda m: None)
            try:
                for _ in range(2):
                    net = core.state()["modules"]["devices"][0]["net"][0]
                    self.assertEqual((net["address"], net["port"]), ("127.0.1.1", 35021))
                    if net["status"] == "listening":                                # else the app runs on this machine
                        c = Client(("127.0.1.1", 35021))
                        self.assertEqual(c.data(s(1300, 0, 5))[1], b"XCS")
                        core.restart("test")
                        c.close()
                info = core.put_device(DEV, {"settings": {"serial": "A1"}})
                self.assertEqual(info["settings"]["serial"], "A1")
                for bad in (5, "x" * 300):
                    with self.assertRaises(ValueError):
                        core.put_device(DEV, {"settings": {"serial": bad}})
            finally:
                core.stop()


