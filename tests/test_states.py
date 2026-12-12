# SPDX-License-Identifier: MIT

"""EtherCAT states: the master's (master_state) and one device's (slave_state), as the real master's nodes."""

import os
import tempfile
import time
import unittest

from app import shm
from app.sim import MASTER, Sim
from tests.test_app import REC, ROOT, default_bus, soe_req
from tests.test_sip import DEV, Client, s

STATE = MASTER + "admin/fieldbus_status/master_state"
SLAVE = MASTER + "device_access/slave_state"
ONLINE = MASTER + "device_access/slave_online_info"
SOE = MASTER + "device_access/soe/parameter"
ADDR = {"addressType": "autoincrement", "address": 0}


class StatesTest(unittest.TestCase):

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        self.sim = Sim(REC, bus=default_bus(), builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda *a: None,
                       cache_dir=self.cache.name)
        self.run_ = self.sim.devices.runs[0]
        self.assertEqual(self.run_.status, "running")

    def tearDown(self):
        self.sim.close()
        self.cache.cleanup()

    def put(self, name, value):
        shm.put(self.sim.images["output"], self.sim.areas["output"]["vars"][f"{DEV}/MDT.{name}"], value)

    def get(self, name):
        return shm.get(self.sim.images["input"], self.sim.areas["input"]["vars"][name if "/" in name else f"{DEV}/AT.{name}"])

    def master(self, state):
        a = self.sim.write(STATE, {"request": {"newState": state}})
        self.assertEqual(a.result, "OK", a.note)
        return a

    def slave(self, state):
        return self.sim.write(SLAVE, {"request": dict(ADDR, newState=state)})

    def al(self):
        online = self.sim.read(ONLINE, {"request": ADDR}).value["response"]["alStatus"]
        name = self.sim.read(SLAVE, {"request": ADDR}).value["response"]
        self.assertEqual({"init": 1, "preop": 2, "safeop": 4, "op": 8, "bootstrap": 3}[name["currentState"]], online)
        self.assertEqual(name["currentState"], name["requestedState"])
        return online

    def follow(self, position):
        self.put("Servodrive_profile_Control_word", 0xE000)
        self.put("Cyclic_Position_control_Command_value", position)
        self.sim.cycle()

    def test_devices_follow_the_master_step_by_step(self):
        self.assertEqual(self.al(), 8)
        self.assertIn("op -> safeop -> preop -> init", self.master("init").note)
        self.assertEqual((self.al(), self.get("Master/States.Current"), self.get("Master/SyncUnits/default.WkcValidIn")), (1, 1, False))
        self.assertIn("init -> preop -> safeop -> op", self.master("op").note)
        self.assertEqual((self.al(), self.get("Master/States.Current"), self.get("Master/SyncUnits/default.WkcValidIn")), (8, 8, True))
        self.master("init")
        self.master("bootstrap")
        self.assertEqual(self.al(), 3)
        self.master("op")
        self.follow(4711)
        self.assertEqual(self.get("Position_Controller_Position_actual_value"), 4711)

    def test_safeop_ignores_the_outputs(self):
        self.follow(1000)
        self.assertEqual(self.get("Servodrive_profile_Status_word") & 0xC008, 0xC008)
        self.master("safeop")
        self.follow(2000)
        self.assertEqual(self.get("Servodrive_profile_Status_word") & 0xC008, 0x8000)        # off, inputs still alive
        self.assertEqual(self.get("Position_Controller_Position_actual_value"), 1000)
        self.master("op")
        self.follow(2000)
        self.assertEqual(self.get("Position_Controller_Position_actual_value"), 2000)

    def test_no_process_data_below_safeop(self):
        self.follow(1000)
        before = bytes(self.sim.images["input"])
        self.assertEqual(self.slave("preop").result, "OK")
        n = self.sim.devices.device_state(0)["cycles"]
        self.follow(2000)
        self.assertEqual(self.get("Position_Controller_Position_actual_value"), 1000)
        self.assertEqual(self.sim.devices.device_state(0)["cycles"], n)
        self.assertFalse(self.get("Master/SyncUnits/default.WkcValidIn"))
        self.slave("op")
        self.sim.cycle()
        self.assertNotEqual(bytes(self.sim.images["input"]), before)
        self.assertTrue(self.get("Master/SyncUnits/default.WkcValidIn"))

    def test_parameters_need_preop(self):
        read = {"request": soe_req(76)["request"] if "request" in soe_req(76) else soe_req(76)}
        self.assertEqual(self.sim.read(SOE, read).result, "OK")
        self.master("init")
        a = self.sim.read(SOE, read)
        self.assertEqual(a.result, "FAILED")
        self.assertIn("Init", a.note)
        w = {"request": dict(read["request"], data=[0, 0])}
        self.assertEqual(self.sim.write(SOE, w).result, "FAILED")
        self.master("preop")
        self.assertEqual(self.sim.read(SOE, read).result, "OK")

    def test_one_device(self):
        self.master("safeop")
        a = self.slave("op")
        self.assertEqual(a.result, "FAILED")                       # not above the master
        self.assertEqual(self.slave("preop").result, "OK")
        self.assertEqual(self.al(), 2)
        self.assertEqual(self.sim.state["currentState"], "safeop")
        self.master("op")                                          # takes it along again
        self.assertEqual(self.al(), 8)
        self.assertEqual(self.slave("nonsense").result, "INVALID_VALUE")
        self.assertEqual(self.sim.write(SLAVE, {"request": {"addressType": "autoincrement", "address": 77, "newState": "op"}}).result, "FAILED")
        self.assertEqual(self.sim.read(SLAVE, {"request": {"addressType": "autoincrement", "address": 77}}).result, "FAILED")

    def test_sip_needs_preop(self):
        self.run_.pkg.ports = [0]
        self.sim.devices.listen(self.sim.lock)
        port = self.run_.net[0]
        c = Client((port.address, port.port))
        self.assertEqual(c.connect()[0], 64)
        self.master("init")
        with self.assertRaises(OSError):
            c.data(s(51))
        with self.assertRaises(OSError):
            Client((port.address, port.port)).connect()
        self.assertEqual(port.info()["status"], "off in Init")
        self.master("preop")
        c = Client((port.address, port.port))
        self.assertEqual(c.connect()[0], 64)
        self.assertEqual(port.info()["status"], "listening")
        for _ in range(50):
            if port.info()["connections"] == 1:
                break
            time.sleep(0.02)
        self.assertEqual(port.info()["connections"], 1)
        c.close()


if __name__ == "__main__":
    unittest.main()
