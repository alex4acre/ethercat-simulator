# SPDX-License-Identifier: MIT

"""cia402: the CoE servo drive module, on the two-axis drive of the recorded bus (axis 2 is 0x800 further)."""

import os
import struct
import tempfile
import unittest

from app import coe, shm, wasmhost
from app.eni import Bus
from app.sim import MASTER, Sim
from tests.test_app import REC, ROOT
from tests.test_coe import RO, RW, esi, obj
from tests.test_machine import STATE

T = [("603F", "Error code", "UINT", 16, RO), ("6040", "Controlword", "UINT", 16, RW), ("6041", "Statusword", "UINT", 16, RO), ("605A", "Quick stop option", "INT", 16, RW),
     ("6060", "Modes of operation", "SINT", 8, RW), ("6061", "Modes display", "SINT", 8, RO), ("6064", "Position actual value", "DINT", 32, RO),
     ("606C", "Velocity actual value", "DINT", 32, RO), ("6077", "Torque actual value", "INT", 16, RO), ("607A", "Target position", "DINT", 32, RW),
     ("607C", "Home offset", "DINT", 32, RW), ("60FF", "Target velocity", "DINT", 32, RW), ("6502", "Supported modes", "UDINT", 32, RO)]
LIMIT = '<DataType><Name>DTLIM</Name><BitSize>80</BitSize>' + "".join(
    f"<SubItem><SubIdx>{i}</SubIdx><Name>{n}</Name><Type>{t}</Type><BitSize>{b}</BitSize><BitOffs>{o}</BitOffs><Flags>{RO if i == 0 else RW}</Flags></SubItem>"
    for i, n, t, b, o in ((0, "SubIndex 000", "USINT", 8, 0), (1, "Min", "DINT", 32, 16), (2, "Max", "DINT", 32, 48))) + "</DataType>"


def drive_esi(identity) -> bytes:
    objects = "".join(obj(int(i, 16) + 0x800 * n, name, typ, bits, "", flags) for n in (0, 1) for i, name, typ, bits, flags in T)
    objects += "".join(obj(0x607D + 0x800 * n, "Software position limit", "DTLIM", 80) for n in (0, 1))
    text = esi(identity["productCode"], identity["revisionNumber"], identity["vendorId"]).decode()
    return text.replace("<Objects>", "<Objects>" + objects).replace("<DataTypes>", "<DataTypes>" + LIMIT).encode()


@unittest.skipUnless(wasmhost.available(), "wasmtime not available")
class DriveTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        folder = os.path.join(ROOT, "recordings", "x3-22-1209")
        with open(os.path.join(folder, "master-22.xml"), "rb") as x, open(os.path.join(folder, "master-22.ini"), "rb") as i:
            bus = Bus.parse(x.read(), i.read())
        d = next(d for d in bus.devices if d.identity["vendorId"] == 154)
        self.pos, self.name = d.position, d.name
        os.makedirs(os.path.join(self.dir.name, "devices", d.name))
        self.file = os.path.join(self.dir.name, "devices", d.name, "coe.json")
        with open(self.file, "wb") as f:
            f.write(coe.dump(coe.from_esi(drive_esi(d.identity), d.identity, "drive.xml")))
        self.sim = Sim(REC, bus=bus, data_dir=self.dir.name, builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda *a: None, cache_dir=self.dir.name)
        self.run_ = self.sim.devices.runs[self.pos]

    def tearDown(self):
        self.sim.close()
        self.dir.cleanup()

    def var(self, axis, name):
        side = "input" if name in ("Statusword", "Position_actual_value") else "output"
        vs = self.sim.areas[side]["vars"]
        return side, vs[next(n for n in vs if n.startswith(f"{self.name}/Axis{axis}_") and n.endswith("." + name))]

    def put(self, axis, name, value):
        side, v = self.var(axis, name)
        shm.put(self.sim.images[side], v, value)

    def get(self, axis, name):
        side, v = self.var(axis, name)
        return shm.get(self.sim.images[side], v)

    def step(self, axis, control, cycles=1):
        self.put(axis, "Controlword", control)
        for _ in range(cycles):
            self.sim.cycle()
        return self.get(axis, "Statusword")

    def enable(self, axis):
        return [self.step(axis, c) & 0x6F for c in (6, 7, 15)]

    def axis(self, axis):
        return self.run_.inst.state()["axes"][axis - 1]

    def sdo(self, index, data=None, sub=0):
        r = {"addressType": "autoincrement", "address": -self.pos & 0xFFFF, "objectIndex": index, "subIndex": sub, "flags": "noFlags"}
        if data is not None:
            a = self.sim.write(MASTER + "device_access/coe/sdo", {"request": {**r, "data": list(data)}})
            return a.note if a.result != "OK" else a.result
        return bytes(self.sim.read(MASTER + "device_access/coe/sdo", {"request": {**r, "maxLength": 64}}).value["response"]["data"])

    def test_assigned_by_its_process_data(self):
        self.assertEqual((self.run_.pkg.name, self.run_.status, self.run_.error), ("cia402", "running", ""))
        names = {r.device.name: r.pkg.name for r in self.sim.devices.runs if r.pkg}
        self.assertEqual([n for n, p in names.items() if p == "cia402"], [self.name])

    def test_values_the_esi_leaves_empty(self):
        self.assertEqual((self.sdo(0x6502), self.sdo(0x6D02)), (bytes.fromhex("a0030000"),) * 2)
        self.assertEqual(self.sdo(0x607D), b"\x02")                                  # number of entries
        with open(self.file, encoding="utf-8") as f:
            text = f.read()
        self.assertIn('"assumed": true', text)
        self.assertNotIn("_empty", text)

    def test_states(self):
        self.assertEqual(self.step(1, 0), 0x0250)
        self.assertEqual(self.enable(1), [0x21, 0x23, 0x27])
        self.assertEqual(self.get(2, "Statusword") & 0x6F, 0x40)                     # the other axis stays off
        self.assertEqual(self.step(1, 7) & 0x6F, 0x23)
        self.assertEqual(self.step(1, 6) & 0x6F, 0x21)
        self.assertEqual(self.step(1, 15) & 0x6F, 0x23)                              # one state per cycle
        self.assertEqual(self.step(1, 15) & 0x6F, 0x27)
        self.assertEqual(self.step(1, 11) & 0x6F, 0x07)                              # quick stop, then off by itself (option 2)
        self.assertEqual(self.step(1, 11) & 0x6F, 0x40)
        self.enable(1)
        self.assertEqual(self.step(1, 13) & 0x6F, 0x40)                              # disable voltage
        self.sdo(0x605A, struct.pack("<h", 6))
        self.enable(1)
        self.assertEqual(self.step(1, 11, 3) & 0x6F, 0x07)                           # option 6: stays
        self.assertEqual(self.step(1, 15) & 0x6F, 0x27)

    def test_cyclic_position(self):
        self.put(1, "Target_position", 5000)
        self.step(1, 0, 3)
        self.assertEqual(self.get(1, "Position_actual_value"), 0)                    # off: stands
        self.put(1, "Target_position", 0)
        self.enable(1), self.enable(2)
        self.put(2, "Target_position", -1000)
        self.put(1, "Target_position", 400)
        self.assertEqual(self.step(1, 15) & 0x1000, 0x1000)
        self.assertEqual((self.get(1, "Position_actual_value"), self.get(2, "Position_actual_value")), (400, -1000))
        self.assertEqual(struct.unpack("<i", self.sdo(0x606C))[0], round(400 * 1e6 / self.sim.master.bus.cycle_us))
        self.assertEqual(struct.unpack("<i", self.sdo(0x6864))[0], -1000)
        self.put(1, "Target_position", 900)
        self.assertEqual(self.step(1, 0x10F) & 0x1000, 0)                            # halt
        self.assertEqual(self.get(1, "Position_actual_value"), 400)
        self.assertEqual(self.sim.write(STATE, {"request": {"newState": "safeop"}}).result, "OK")
        self.sim.cycle()
        self.assertEqual((self.get(1, "Statusword") & 0x6F, self.get(1, "Position_actual_value")), (0x40, 400))

    def test_position_runs_over(self):
        top = 2 ** 31 - 1
        self.put(1, "Target_position", top)
        self.enable(1)
        self.step(1, 15)
        self.put(1, "Target_position", -top)
        self.step(1, 15)
        self.assertEqual(self.axis(1)["velocity"], round(2 * 1e6 / self.sim.master.bus.cycle_us))

    def test_velocity_torque_homing(self):
        self.enable(1)
        self.sdo(0x6060, b"\x09")
        self.sdo(0x60FF, struct.pack("<i", 1000))
        self.step(1, 15, 250)
        self.assertEqual(self.sdo(0x6061), b"\x09")
        self.assertAlmostEqual(self.axis(1)["position"], 1000 * 250 * self.sim.master.bus.cycle_us / 1e6, delta=1)
        self.sdo(0x6060, b"\x01")                                                    # profile position: not there
        self.step(1, 15)
        self.assertEqual(self.sdo(0x6061), b"\x09")
        self.sdo(0x6060, b"\x06")
        self.sdo(0x607C, struct.pack("<i", 77))
        self.assertEqual(self.step(1, 15) & 0x1400, 0)
        self.assertEqual(self.step(1, 0x1F) & 0x1400, 0x1400)
        self.assertEqual(self.get(1, "Position_actual_value"), 77)

    def test_software_limits(self):
        self.sdo(0x607D, struct.pack("<i", -100), 1), self.sdo(0x607D, struct.pack("<i", 100), 2)
        self.enable(1)
        self.put(1, "Target_position", 500)
        self.assertEqual(self.step(1, 15) & 0x0800, 0x0800)
        self.assertEqual(self.get(1, "Position_actual_value"), 100)

    def test_faults(self):
        set_ = self.run_.inst.settings
        self.enable(1), self.enable(2)
        set_({"fault": "2:8611"})
        self.sim.cycle()
        self.assertEqual((self.get(1, "Statusword") & 0x4F, self.get(2, "Statusword") & 0x4F), (0x07, 0x08))
        self.assertEqual((self.sdo(0x603F), self.sdo(0x683F)), (b"\0\0", b"\x11\x86"))
        self.assertEqual(self.step(2, 0x80) & 0x4F, 0x08)                            # the cause is still there
        set_({"fault": ""})
        self.assertEqual(self.step(2, 0x80) & 0x4F, 0x08)                            # no rising edge
        self.step(2, 0)
        self.assertEqual(self.step(2, 0x80) & 0x4F, 0x40)
        set_({"power": False})
        self.sim.cycle()
        self.assertEqual((self.get(1, "Statusword") & 0x5F, self.sdo(0x603F)), (0x08, b"\x20\x32"))
        for bad in ("xyz", "0:8611", "3:8611", "2:"):
            with self.assertRaises(wasmhost.ModuleError):
                set_({"fault": bad})

    def test_without_a_dictionary(self):
        os.remove(self.file)
        sim = Sim(REC, bus=self.sim.master.bus, data_dir=self.dir.name, builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda *a: None, cache_dir=self.dir.name)
        run = sim.devices.runs[self.pos]
        self.assertEqual(run.status, "failed")
        self.assertIn("Object dictionary", run.error)
        sim.close()


if __name__ == "__main__":
    unittest.main()
