# SPDX-License-Identifier: MIT

"""The machine side of the devices (app/machine.py): generic-io and the drive's terminals, from the process data to
from_devices and from to_devices back, as a PLC program would use them."""

import os
import tempfile
import unittest

from app import machine, shm, wasmhost
from app.eni import Bus
from app.sim import MASTER, Sim
from tests.test_app import REC, ROOT

DRIVE = "ctrlX_DRIVE_XCS2_F_H_SoE_"
STATE = MASTER + "admin/fieldbus_status/master_state"
FROM, TO = machine.ADDRESS["from_devices"], machine.ADDRESS["to_devices"]


def io_bus() -> Bus:
    """The .22 bus of 2026-12-09: the drive, two couplers, digital, analog, encoder and serial modules, the Titan."""
    folder = os.path.join(ROOT, "recordings", "x3-22-1209")
    with open(os.path.join(folder, "master-22.xml"), "rb") as x, open(os.path.join(folder, "master-22.ini"), "rb") as i:
        return Bus.parse(x.read(), i.read())


@unittest.skipUnless(wasmhost.available(), "wasmtime not available")
class MachineTest(unittest.TestCase):

    native = True

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        self.sim = Sim(REC, bus=io_bus(), builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda *a: None,
                       cache_dir=self.cache.name)
        if not self.native:
            self.sim.devices.loop.native = None

    def tearDown(self):
        self.sim.close()
        self.cache.cleanup()

    def put(self, area, name, value):
        shm.put(self.sim.images[area], self.sim.areas[area]["vars"][name], value)

    def get(self, area, name):
        return shm.get(self.sim.images[area], self.sim.areas[area]["vars"][name])

    def master(self, state):
        self.assertEqual(self.sim.write(STATE, {"request": {"newState": state}}).result, "OK")

    def test_modules(self):
        got = {r.device.name: (r.pkg.name if r.pkg else "", r.status) for r in self.sim.devices.runs}
        self.assertEqual(got.pop(DRIVE), ("soe-servo", "running"))
        self.assertEqual(got.pop("Titan_01280002"), ("", "no module"))       # not Rexroth: chosen on the page
        self.assertEqual(set(got.values()), {("generic-io", "running")}, got)

    def test_digital(self):
        for n in range(1, 9):                                                # each channel alone: no neighbour moves
            for m in range(1, 9):
                self.put("output", f"XI112108/Out_Channel_{m}.Value", m == n)
                self.put("to_devices", f"XI112108/In_Channel_{m}.Value", m == n)
            self.sim.cycle()
            for m in range(1, 9):
                self.assertEqual(self.get("from_devices", f"XI112108/Out_Channel_{m}.Value"), m == n)
                self.assertEqual(self.get("input", f"XI112108/In_Channel_{m}.Value"), m == n)

    def test_analog_and_arrays(self):
        self.put("output", "XI422202/Channel_1.Value", -12345)
        self.put("output", "XI422202/Channel_2.Value", 32767)
        self.put("output", "XI522001/Transmit_data.Value", list(range(30)))
        self.put("to_devices", "XI522001/Receive_data.Value", list(range(100, 130)))
        self.put("to_devices", "XI522001/State.Receive_request", True)
        self.put("to_devices", "XI190202/Channel_2_Sample_0.Value_0", 200)
        self.sim.cycle()
        self.assertEqual(self.get("from_devices", "XI422202/Channel_1.Value"), -12345)
        self.assertEqual(self.get("from_devices", "XI422202/Channel_2.Value"), 32767)
        self.assertEqual(self.get("from_devices", "XI522001/Transmit_data.Value"), list(range(30)))
        self.assertEqual(self.get("input", "XI522001/Receive_data.Value"), list(range(100, 130)))
        self.assertTrue(self.get("input", "XI522001/State.Receive_request"))
        self.assertFalse(self.get("input", "XI522001/State.Transmit_accept"))
        self.assertEqual(self.get("input", "XI190202/Channel_2_Sample_0.Value_0"), 200)

    def test_status_is_not_wired(self):
        self.assertFalse([n for n in self.sim.areas["to_devices"]["vars"] if "voltage" in n.lower() or n.endswith(".Error")])
        self.sim.cycle()
        self.assertTrue(self.get("input", "XB_EC_12/State.Periphery_voltage_ok"))
        self.assertEqual(self.get("input", "XB_EC_12/UP_Supply_periphery.UP_Voltage"), 24000)
        self.assertTrue(self.get("input", "XI422202/Device_state.Periphery_voltage_ok"))
        run = next(r for r in self.sim.devices.runs if r.device.name == "XB_EC_12")
        run.inst.settings({"supply": False, "error": True})
        self.sim.cycle()
        self.assertFalse(self.get("input", "XB_EC_12/State.Periphery_voltage_ok"))
        self.assertTrue(self.get("input", "XB_EC_12/State.UP_Undervoltage"))
        self.assertTrue(self.get("input", "XB_EC_12/State.Error"))
        self.assertEqual(self.get("input", "XB_EC_12/UP_Supply_periphery.UP_Voltage"), 0)
        self.assertEqual(self.get("input", "XB_EC_12/UL_Supply_logic.UL_Voltage"), 24000)
        self.assertFalse(self.get("input", "XB_EC_12_2/State.Error"))         # the other one is untouched

    def test_drive(self):
        out = lambda n, v: self.put("output", f"{DRIVE}/MDT.{n}", v)
        out("Servodrive_profile_Control_word", 0xE000)
        out("Cyclic_Position_control_Command_value", 3923469)
        out("Target_velocity", -36621)
        self.put("to_devices", f"{DRIVE}/Torque", 12.5)
        self.sim.cycle()
        self.assertEqual(self.get("from_devices", f"{DRIVE}/Position"), 392.3469)          # mm, as the .par has it
        self.assertEqual(self.get("from_devices", f"{DRIVE}/Velocity"), -36.621)           # mm/min
        self.assertTrue(self.get("from_devices", f"{DRIVE}/Enabled"))
        self.assertTrue(self.get("from_devices", f"{DRIVE}/Following"))
        self.assertEqual(self.get("input", f"{DRIVE}/AT.Torque_Force_Torque_actual_value"), 125)   # 0.1 %
        self.assertEqual(self.sim.areas["from_devices"]["vars"][f"{DRIVE}/Position"]["metadata"]["unit"], "mm")
        for bad in (float("nan"), 1e300, -1e300):                              # never a trap, never out of range
            self.put("to_devices", f"{DRIVE}/Torque", bad)
            self.sim.cycle()
            self.assertLessEqual(abs(self.get("input", f"{DRIVE}/AT.Torque_Force_Torque_actual_value")), 32767)
        self.assertEqual(self.sim.devices.runs[0].status, "running")

    def test_states(self):
        self.put("output", "XI112108/Out_Channel_3.Value", True)
        self.put("output", f"{DRIVE}/MDT.Servodrive_profile_Control_word", 0xE000)
        self.sim.cycle()
        self.assertTrue(self.get("from_devices", "XI112108/Out_Channel_3.Value"))
        self.master("safeop")                                                  # off at once, without a cycle
        self.assertFalse(self.get("from_devices", "XI112108/Out_Channel_3.Value"))
        self.assertFalse(self.get("from_devices", f"{DRIVE}/Enabled"))
        self.put("to_devices", "XI112108/In_Channel_1.Value", True)
        self.sim.cycle()
        self.assertFalse(self.get("from_devices", "XI112108/Out_Channel_3.Value"))
        self.assertTrue(self.get("input", "XI112108/In_Channel_1.Value"))      # inputs work in SafeOp
        self.master("preop")
        self.put("to_devices", "XI112108/In_Channel_1.Value", False)
        self.sim.cycle()
        self.assertTrue(self.get("input", "XI112108/In_Channel_1.Value"))      # no process data: the last value stays
        self.master("op")
        self.sim.cycle()
        self.assertFalse(self.get("input", "XI112108/In_Channel_1.Value"))
        self.assertTrue(self.get("from_devices", "XI112108/Out_Channel_3.Value"))

    def test_nodes(self):
        paths = self.sim.served_paths()
        base = TO + "/data/XI112108/"
        self.assertIn(base + "In_Channel_1.Value", paths)
        self.assertNotIn(TO, paths)                           # the area itself: the library
        self.assertEqual(self.sim.nodes[FROM + "/data"]["browse"],
                         ["Simulator", "XI112108", "XI422202", "XI522001", DRIVE])
        self.assertEqual(self.sim.write(base + "In_Channel_4.Value", True).result, "OK")
        self.sim.cycle()
        self.assertTrue(self.get("input", "XI112108/In_Channel_4.Value"))
        self.assertTrue(self.sim.read(MASTER + "realtime_data/input/data/XI112108/In_Channel_4.Value").value)
        self.assertEqual(self.sim.nodes[FROM + f"/data/{DRIVE}/Position"]["vtype"], "FLOAT64")
        self.assertEqual(self.sim.nodes[FROM + "/data/XI522001/Transmit_data.Value"]["vtype"], "ARRAY_UINT8")
        self.assertFalse(self.sim.ops(FROM + f"/data/{DRIVE}/Position")["write"])

    def test_shape_of_the_masters_areas(self):
        """PLC Engineering makes modules from the EtherCAT master's areas: ours have the same form."""
        self.assertEqual((FROM.rsplit("/", 2)[1:], TO.rsplit("/", 2)[1:]), (["realtime_data", "input"], ["realtime_data", "output"]))
        master = self.sim.areas["input"]["vars"]["XI112108/In_Channel_1.Value"]["metadata"]
        for area in ("from_devices", "to_devices"):
            for v in self.sim.areas[area]["vars"].values():
                refs = {r["type"]: r["targetAddress"] for r in v["metadata"]["references"]}
                self.assertEqual(set(refs), {r["type"] for r in master["references"]})
                self.assertEqual(refs["validRealtimeAddress"], FROM)
                self.assertIn(refs["validRealtimeVariableNames"], self.sim.areas["from_devices"]["vars"])
        self.assertEqual(self.sim.read(FROM + "/data").value, list(self.sim.image("from_devices")))

    def test_valid(self):
        for state, valid in (("op", True), ("safeop", True), ("preop", False), ("init", False), ("op", True)):
            self.master(state)
            self.sim.cycle()
            self.assertEqual(self.get("from_devices", machine.VALID), valid, state)

    def test_values_that_do_not_fit(self):
        base = TO + "/data/"
        for name, good, bad in ((f"{DRIVE}/Torque", 5, ["x", None, {"type": "double", "value": 5.0}, [1]]),
                                ("XI190202/Channel_1_Sample_0.Value_0", 255, [256, -1, 1.5, "1", None, {"value": 1}]),
                                ("XI112108/In_Channel_1.Value", True, ["false", None, {"type": "bool8", "value": False}])):
            self.assertEqual(self.sim.write(base + name, good).result, "OK")
            for v in bad:
                self.assertEqual(self.sim.write(base + name, v).result, "INVALID_VALUE", (name, v))
            self.assertEqual(self.get("to_devices", name), good)               # a refused value changes nothing
        self.assertEqual(self.sim.write(base + "XI112108/In_Channel_1.Value", False).result, "OK")
        self.assertFalse(self.get("to_devices", "XI112108/In_Channel_1.Value"))

    def test_the_page_sets_an_input_at_its_terminal(self):
        self.assertEqual(self.sim.set_input("XI112108/In_Channel_2.Value", True).result, "OK")
        for _ in range(3):
            self.sim.cycle()
        self.assertTrue(self.get("input", "XI112108/In_Channel_2.Value"))      # not overwritten by the next cycle

    def test_layout(self):
        for area in ("from_devices", "to_devices"):
            a = self.sim.areas[area]
            used = set()
            for v in a["vars"].values():
                bits = set(range(v["bitoffset"], v["bitoffset"] + v["bitsize"]))
                self.assertFalse(bits & used, v["name"])
                self.assertLessEqual(max(bits) + 1, a["size"] * 8)
                if v["bitsize"] >= 8:
                    self.assertEqual(v["bitoffset"] % min(v["bitsize"], 64) if v["bitsize"] <= 64 else v["bitoffset"] % 8, 0)
                used |= bits

    def test_cycle_budget(self):
        self.sim.devices.loop.native = None
        self.sim.cycle()
        for r in self.sim.devices.runs:
            if r.inst:
                used = r.pkg.cycle_fuel - r.inst.store.get_fuel()
                self.assertLess(used, r.pkg.cycle_fuel // 2, (r.device.name, used))


class BitFieldTest(unittest.TestCase):
    """Fields of 2 to 7 bits (ENI BIT2: limit switches of the analog input XI modules, .22 on 2026-12-11)."""

    def test_all_places(self):
        for size in range(2, 8):
            for off in range(0, 25 - size):
                for old in (0x00, 0xFF):
                    var = {"name": "x", "type": "types/plc/byte", "bitoffset": off, "bitsize": size}
                    img = bytearray([old] * 3)
                    for value in (0, 1, (1 << size) - 1):
                        shm.put(img, var, value)
                        self.assertEqual(shm.get(img, var), value)
                        rest = int.from_bytes(img, "little") | ((1 << size) - 1) << off
                        self.assertEqual(rest, 0xFFFFFF if old else ((1 << size) - 1) << off)      # neighbours untouched
                    self.assertEqual(len(img), 3)
                    with self.assertRaises(ValueError):
                        shm.put(img, var, 1 << size)


class MachinePythonLoopTest(MachineTest):
    """The same with the Python cycle loop (the fallback without _cycle.so)."""
    native = False


@unittest.skipUnless(wasmhost.available(), "wasmtime not available")
class BadTerminalsTest(unittest.TestCase):
    """The native loop copies the buffers unchecked: a module must not name memory that isn't its own."""

    def test_refused(self):
        import json

        class Mem:
            def data_len(self, store):
                return 65536
        ok = {"name": "a", "type": "types/plc/byte", "bitoffset": 0, "bitsize": 8}
        for side in ({"ptr": 65530, "len": 8, "vars": [ok]}, {"ptr": -8, "len": 8, "vars": [ok]},
                     {"ptr": 8, "len": 1 << 20, "vars": [ok]}, {"ptr": 8, "len": 1, "vars": [dict(ok, bitoffset=1)]},
                     {"ptr": 8, "len": 8, "vars": [ok, ok]}, {"ptr": 8, "len": 8, "vars": [dict(ok, bitsize=-1)]}):
            inst = wasmhost.Instance.__new__(wasmhost.Instance)
            inst.f, inst.store, inst.mem = {"terminals": None}, None, Mem()
            inst.pkg = type("P", (), {"name": "bad"})
            inst.call = lambda name: 0
            inst._packed = lambda v, side=side: json.dumps({"to": side}).encode()
            with self.assertRaises(wasmhost.ModuleError, msg=side):
                inst.terminals()
            self.assertEqual(inst.terms, {})


if __name__ == "__main__":
    unittest.main()
