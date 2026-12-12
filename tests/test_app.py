# SPDX-License-Identifier: MIT

"""Unit tests without the Data Layer library:  python3 -m unittest -q
(tests/integration/dl_check.py checks the Data Layer side; tests/framework/ the framework copy the app ships)."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import app
from app import shm, web
from app.core import ConfigError, Core
from app.fake import FakeBus
from app.framework.web import TcpServer
from app.recording import Recording
from app.sim import MASTER, RT, Sim, autoinc_pos, idn_text

BASE = "/" + app.NAME
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "app", "data", "master.jsonl")
REC = Recording(DATA)
SOE = MASTER + "device_access/soe/parameter"


def soe_req(idn, flags="value", pos=0, data=None):
    r = {"addressType": "autoincrement", "address": (-pos) & 0xFFFF, "driveNumber": 0, "elementFlags": flags,
         "idn": idn, "maxLength": 1024}
    if data is not None:
        r["data"] = data
    return {"request": r}


class SimTest(unittest.TestCase):

    def setUp(self):
        self.sim = Sim(REC)

    def test_recorded_value_and_errors(self):
        a = self.sim.read(MASTER + "admin/fieldbus_status/master_state")
        # recorded (0.1.2) or the state machine's answer (bus from an ENI)
        self.assertEqual((a.result, a.kind), ("OK", "json" if self.sim.master else "fbs"))
        self.assertEqual(a.type_address, "types/ethercat/master/master_state")
        self.assertEqual(self.sim.read(MASTER + "no/such").result, "INVALID_ADDRESS")
        # a node that needs arguments, read without them: the recorded error
        self.assertEqual(self.sim.read(SOE).result, "TYPE_MISMATCH")

    def test_soe_read_write(self):
        a = self.sim.read(SOE, soe_req(76))
        self.assertEqual(a.result, "OK")
        self.assertEqual(a.value["response"]["data"], [0x41, 0])
        self.assertEqual(self.sim.read(SOE, soe_req(76, "attribute")).result, "OK")
        self.assertEqual(self.sim.write(SOE, soe_req(76, data=[0x42, 0])).result, "OK")
        self.assertEqual(self.sim.read(SOE, soe_req(76)).value["response"]["data"], [0x42, 0])
        self.assertEqual(self.sim.read(SOE, soe_req(76, pos=3)).result, "FAILED")      # no device there
        self.assertEqual(self.sim.read(SOE, soe_req(9999)).result, "FAILED")           # not on this drive

    def test_online_info_by_both_address_types(self):
        a = self.sim.read(MASTER + "device_access/slave_online_info", {"request": {"addressType": "autoincrement", "address": 0}})
        self.assertEqual(a.value["response"]["ethercatAddr"], 1001)
        self.assertEqual(autoinc_pos({"addressType": "fixed", "address": 1001}, REC.slaves), 0)
        a = self.sim.read(MASTER + "device_access/slave_online_info", {"request": {"addressType": "autoincrement", "address": 0xFFFF}})
        self.assertEqual(a.result, "FAILED")                       # only one device on the recorded bus

    def test_device_calls_as_motion_sends_them(self):
        fp = lambda a: {"request": {"addressType": "fixedphysical", "address": a}}
        a = self.sim.read(MASTER + "device_access/slave_status", fp(1001))
        self.assertEqual((a.result, a.value), ("OK", {"response": {"status": 0}}))
        a = self.sim.read(MASTER + "device_access/slave_config_info", fp(1001))
        self.assertEqual(a.value["response"]["slaveName"], "ctrlX_DRIVE_XCS2_F_H_SoE_")
        a = self.sim.read(MASTER + "device_access/aoe/config_info", fp(1001))
        self.assertEqual(a.result, "FAILED")
        self.assertIn("Protocol not supported", a.note)
        # the request's other fields select the answer (MOTION's axis page)
        a = self.sim.read(MASTER + "device_access/coe/profile_channel_info", {"request": {**fp(1001)["request"], "channel": 0}})
        self.assertIn("Invalid index", a.note)
        # a method the master serves on write, the address inside addressedRequest
        a = self.sim.write(MASTER + "device_access/slave_variables/config_info",
                           {"request": {"addressedRequest": fp(1001)["request"], "varType": "output"}})
        names = [v["variableInfo"]["name"] for v in a.value["response"]["slVarConfInfoResponseList"]]
        self.assertIn("ctrlX_DRIVE_XCS2_F_H_SoE_/MDT.Servodrive_profile_Control_word", names)
        self.assertEqual(self.sim.read(MASTER + "device_access/slave_status", fp(1009)).result, "FAILED")
        req = soe_req(76)
        req["request"].update(addressType="fixedphysical", address=1001)
        self.assertEqual(self.sim.read(SOE, req).value["response"]["data"], [0x41, 0])

    def test_soe_elements_from_the_parameter_file(self):
        a = self.sim.read(SOE, soe_req(92, "maxValue"))
        self.assertEqual(a.result, "OK")
        name = bytes(self.sim.read(SOE, soe_req(99, "name")).value["response"]["data"][4:]).decode()
        self.assertEqual(name, "Class 1 diagnostics: C0500 Reset command")
        a = self.sim.read(SOE, soe_req(99, "unit"))
        self.assertEqual(a.result, "FAILED")
        self.assertIn("No unit", a.note)

    def test_procedure_command_as_motion_runs_s_0_0099(self):
        now = [100.0]
        drive = self.sim.drives[0]
        drive.clock = lambda: now[0]
        state = lambda: self.sim.read(SOE, soe_req(99, "dataState")).value["response"]["data"]
        self.assertTrue(drive.is_command(99))
        self.assertFalse(drive.is_command(76))
        self.assertEqual(state(), [0, 0])
        self.sim.write(SOE, soe_req(99, data=[0, 0]))
        self.sim.write(SOE, soe_req(99, data=[3, 0]))
        self.assertEqual(state(), [7, 0])                          # in process
        now[0] += 0.2
        self.assertEqual(state(), [3, 0])                          # executed
        self.assertTrue(drive.change_bit)
        self.sim.write(SOE, soe_req(99, data=[0, 0]))              # the master clears the command
        self.assertEqual(state(), [0, 0])
        self.assertFalse(drive.change_bit)

    def test_status_word_follows_the_control_word(self):
        var = lambda area, suffix: next(v for n, v in self.sim.areas[area]["vars"].items() if n.endswith(suffix))
        cw, sw = var("output", "MDT.Servodrive_profile_Control_word"), var("input", "AT.Servodrive_profile_Status_word")
        cmd, act = var("output", "Cyclic_Position_control_Command_value"), var("input", "Position_actual_value")
        out = bytearray(self.sim.image("output"))
        shm.put(out, cw, 0x4000)                                   # enable only (as MOTION before Drive On)
        shm.put(out, cmd, 123456)
        self.sim.set_image("output", bytes(out))
        self.sim.cycle()
        s = shm.get(self.sim.image("input"), sw)
        self.assertEqual(s & 0xC000, 0x8000)                       # Ab
        self.assertFalse(s & 0x08)
        self.assertNotEqual(shm.get(self.sim.image("input"), act), 123456)
        shm.put(out, cw, 0xE000)                                   # Drive On + enable, no halt
        self.sim.set_image("output", bytes(out))
        self.sim.cycle()
        s = shm.get(self.sim.image("input"), sw)
        self.assertEqual(s & 0xC000, 0xC000)                       # AF
        self.assertTrue(s & 0x08)                                  # follows command values
        self.assertEqual(shm.get(self.sim.image("input"), act), 123456)

    def test_writes_are_stored(self):
        p = MASTER + "admin/fieldbus_status/master_state"
        self.assertEqual(self.sim.write(p, {"request": {"newState": "init"}}).result, "OK")
        a = self.sim.read(p)
        expected = {"response": {"currentState": "init", "requestedState": "init"}} if self.sim.master \
            else {"request": {"newState": "init"}}           # with a bus: the master's state machine
        self.assertEqual((a.kind, a.value), ("json", expected))

    def test_process_image(self):
        self.assertEqual(self.sim.read(RT + "input/data/Master/States.Current").value, 8)      # OP, as recorded
        self.sim.write(RT + "input/data/Master/States.Current", 2)
        v = self.sim.areas["input"]["vars"]["Master/States.Current"]
        self.assertEqual(shm.get(self.sim.image("input"), v), 2)
        old = self.sim.image("output")
        new = bytearray(old)
        first = min(self.sim.areas["output"]["vars"].values(), key=lambda v: v["bitoffset"])
        new[first["bitoffset"] // 8] ^= 1 << (first["bitoffset"] % 8)
        self.assertIn(first["name"], self.sim.output_changes(old, bytes(new)))

    def test_log(self):
        self.sim.read(SOE, soe_req(76))
        e = self.sim.log_since(0)[-1]
        self.assertEqual((e["op"], e["path"], e["result"]), ("read", SOE, "OK"))
        self.assertIn("S-0-0076", e["answer"])
        self.assertEqual(self.sim.summary()[0]["calls"], 1)

    def test_served_paths_leave_the_areas_to_the_library(self):
        paths = self.sim.served_paths()
        self.assertNotIn(RT + "input", paths)
        self.assertNotIn(RT + "input/map", paths)
        self.assertIn(MASTER + "admin/fieldbus_status/master_state", paths)

    def test_values_in_images(self):
        img = bytearray(4)
        shm.put(img, {"name": "w", "bitoffset": 8, "bitsize": 16, "type": "types/plc/uint"}, 0x1234)
        shm.put(img, {"name": "b", "bitoffset": 3, "bitsize": 1, "type": "types/plc/bool"}, True)
        self.assertEqual(img, bytearray([0x08, 0x34, 0x12, 0]))
        self.assertEqual(shm.get(bytes(img), {"name": "w", "bitoffset": 8, "bitsize": 16, "type": "types/plc/uint"}), 0x1234)
        self.assertEqual(idn_text(0x8000 + 4000), "P-0-4000")


def default_bus():
    from app.eni import Bus
    d = os.path.join(ROOT, "app", "data")
    with open(os.path.join(d, "default-eni.xml"), "rb") as x, open(os.path.join(d, "default-eni.ini"), "rb") as i:
        return Bus.parse(x.read(), i.read())


class SimFromEniTest(SimTest):
    """The same checks with the bus built from the ENI (0.2 core) instead of the recorded maps and answers."""

    def setUp(self):
        super().setUp()
        self.sim = Sim(REC, bus=default_bus())

    def test_bus_answers_come_from_the_eni(self):
        a = self.sim.read(MASTER + "device_access/slave_config_info",
                          {"request": {"addressType": "fixedphysical", "address": 1001}})
        self.assertEqual(a.result, "OK")
        self.assertIn("from the ENI", a.note)
        self.assertEqual(a.value["response"]["slaveName"], "ctrlX_DRIVE_XCS2_F_H_SoE_")
        self.assertEqual(self.sim.areas["input"]["size"], 208)
        self.assertIn("meta_json", self.sim.nodes[RT + "input/data/Master/Task.CycleTime"])


WASMTIME = os.path.join(ROOT, ".dev", "wasmtime-x86_64")      # unzipped wheel (the snap bundles its own)
if os.path.isdir(WASMTIME) and WASMTIME not in __import__("sys").path:
    __import__("sys").path.insert(0, WASMTIME)


@unittest.skipUnless(__import__("app.wasmhost", fromlist=["x"]).available(), "wasmtime not available")
class SimWithModulesTest(SimTest):
    """The same checks with the XCS2 simulated by the soe-servo WebAssembly module (built-in .par)."""

    def setUp(self):
        self.cache = tempfile.TemporaryDirectory()
        self.sim = Sim(REC, bus=default_bus(), builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda m: None,
                       cache_dir=self.cache.name)
        run = self.sim.devices.runs[0]
        self.assertEqual((run.status, run.error), ("running", ""))

    def tearDown(self):
        self.sim.close()
        self.cache.cleanup()

    def test_status_word_bit_0_toggles_every_cycle(self):
        sw = next(v for n, v in self.sim.areas["input"]["vars"].items() if n.endswith("AT.Servodrive_profile_Status_word"))
        words = []
        for _ in range(20):
            self.sim.cycle()
            words.append(shm.get(self.sim.image("input"), sw))
        self.assertTrue(all((a ^ b) == 1 for a, b in zip(words, words[1:])), [hex(w) for w in words])

    def test_module_answers_soe(self):
        a = self.sim.read(SOE, soe_req(76))
        self.assertIn("(module)", a.note)
        self.assertEqual(a.value["response"]["data"], [0x41, 0])
        self.assertEqual(self.sim.drives, {})        # no 0.1.2 Python drive next to the module

    def test_procedure_command_as_motion_runs_s_0_0099(self):
        """In the module: real time, command_ms (100 ms by default)."""
        import time as _t
        state = lambda: self.sim.read(SOE, soe_req(99, "dataState")).value["response"]["data"]
        self.assertEqual(state(), [0, 0])
        self.assertEqual(self.sim.read(SOE, soe_req(76, "dataState")).value["response"]["data"], [0, 0])
        self.sim.write(SOE, soe_req(99, data=[0, 0]))
        self.sim.write(SOE, soe_req(99, data=[3, 0]))
        self.assertEqual(state(), [7, 0])                          # in process
        _t.sleep(0.15)
        self.assertEqual(state(), [3, 0])                          # executed
        self.sim.cycle()
        sw = self.sim.areas["input"]["vars"]["ctrlX_DRIVE_XCS2_F_H_SoE_/AT.Servodrive_profile_Status_word"]
        self.assertTrue(shm.get(self.sim.images["input"], sw) & 0x20)      # command change bit
        self.sim.write(SOE, soe_req(99, data=[0, 0]))              # the master clears the command
        self.assertEqual(state(), [0, 0])
        self.sim.cycle()
        self.assertFalse(shm.get(self.sim.images["input"], sw) & 0x20)


class CoreTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.core = Core(os.path.join(self.dir.name, app.NAME), FakeBus(), DATA, os.path.join(self.dir.name, "logs"),
                         log=lambda m: None)

    def tearDown(self):
        self.core.stop()
        self.dir.cleanup()

    def test_settings(self):
        self.assertIsNone(self.core.config["cycle_ms"])
        self.core.update_config({"cycle_ms": 2})
        for bad in ({"cycle_ms": 0}, {"cycle_ms": "x"}, {"other": 1}):
            with self.assertRaises(ConfigError):
                self.core.update_config(bad)

    def test_cycle_time(self):
        node = "scheduler/tasks/ctrlXAutomation/properties"
        bus = self.core.bus = FakeBus({})
        self.assertEqual(self.core.update_cycle(), {"ms": 4.0, "source": "eni", "task_ms": None, "warning": ""})
        self.core.bus = bus = FakeBus({node: {"cycletime": 2000}})
        self.core.dl = type("Dl", (), {"cycle_ms": 4.0, "stop": lambda s: None, "status": {}})()
        self.core.update_cycle()                               # automatic: follows the scheduler, also while running
        self.assertEqual((self.core.dl.cycle_ms, self.core.cycle["source"], self.core.cycle["warning"]), (2.0, "scheduler", ""))
        self.core.update_config({"cycle_ms": 4})               # a number wins, with a warning
        self.assertEqual((self.core.dl.cycle_ms, self.core.cycle["source"]), (4.0, "setting"))
        self.assertIn("every 2 ms", self.core.state()["cycle"]["warning"])
        self.core.update_config({"cycle_ms": None})
        self.assertEqual(self.core.dl.cycle_ms, 2.0)
        self.core.bus = FakeBus({node: {"cycletime": 500}})    # faster than the simulator can go
        self.assertEqual(self.core.update_cycle()["ms"], 1.0)
        self.assertTrue(self.core.cycle["warning"])

    def test_realtime_bundle(self):
        """core finds the bundle later, rebuilds after a restart of the automation core, arms with a new cycle time."""
        from app import rtbundle
        why, armed = [], []
        self.core.restart = why.append
        self.core.check_realtime()                             # not on a Data Layer: nothing to do
        self.core._served_on = (None, None)
        connect, rtbundle.connect = rtbundle.connect, lambda system, wait=0: True
        self.addCleanup(setattr, rtbundle, "connect", connect)
        self.core.check_realtime()
        rtbundle.rt = object()
        self.addCleanup(setattr, rtbundle, "rt", None)
        self.core.dl = type("Dl", (), {"cycle_ms": 4.0, "stop": lambda s: None, "lost": False, "arm": lambda s: armed.append(s.cycle_ms),
                                       "status": {"trigger": "scheduler", "tripped": True, "watchdog": "on", "trigger_error": ""}})()
        self.core.check_realtime()
        self.assertEqual(len(why), 1)
        self.core.dl.lost = True
        self.core.check_realtime()
        self.assertEqual(len(why), 2)
        c = self.core.state()["cycle"]
        self.assertEqual((c["trigger"], c["tripped"], c["watchdog"], c["trigger_error"]), ("scheduler", True, "on", ""))
        self.core.update_config({"cycle_ms": 2})
        self.assertEqual(armed, [2.0])

    def test_log_file(self):
        self.core.sim.read(SOE, soe_req(76))
        with open(self.core.log_path) as f:
            self.assertEqual(json.loads(f.readline())["path"], SOE)


class WebTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        web.core = Core(os.path.join(cls.dir.name, "activeConfiguration", app.NAME), FakeBus(), DATA,
                        os.path.join(cls.dir.name, "logs"), log=lambda m: None)
        web.RequestHandler.www_dir = os.path.join(ROOT, "www")
        cls.server = TcpServer(("127.0.0.1", 0), web.RequestHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web.core.stop()
        cls.dir.cleanup()

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + BASE + "/api/v1" + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=5) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw and r.headers.get_content_type() == "application/json" else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_page_is_served(self):
        for path in ("/", "/framework/ctrlx.js", "/framework/ui.js", "/app.js", "/style.css"):
            with self.opener.open(self.base + BASE + path, timeout=5) as r:
                self.assertEqual(r.status, 200, path)

    def test_state_log_summary(self):
        web.core.sim.read(SOE, soe_req(77))
        status, s = self.call("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(s["recording"]["slaves"], 1)
        status, log = self.call("GET", "/log?since=0")
        self.assertTrue(any(e["path"] == SOE for e in log["entries"]))
        self.assertTrue(self.call("GET", "/summary")[1])
        status, raw = self.call("GET", "/log/file")
        self.assertEqual(status, 200)
        self.assertIn(b"soe/parameter", raw)
        self.assertEqual(self.call("DELETE", "/log")[0], 204)

    def test_report(self):
        web.core.sim.write(SOE, soe_req(326, data=[1, 0, 0, 0]))
        status, raw = self.call("GET", "/report")
        self.assertEqual(status, 200)
        r = raw if isinstance(raw, dict) else json.loads(raw)
        self.assertEqual(r["plug_datalayer_shm"], "not in a snap (development mode)")
        self.assertIn({"pos": 0, "idn": 326, "data": [1, 0, 0, 0]}, r["written"]["soe"])
        self.assertTrue(any(a["path"] == SOE for a in r["accesses"]))
        self.assertIn("motion/state/opstate", r["motion_snapshot"])
        self.assertTrue(os.path.exists(r["saved_as"]))

    def test_report_folds_repeated_polls(self):
        from app.core import collapse
        e = lambda n, t, data: {"n": n, "t": t, "op": "read", "path": SOE, "args": data, "result": "OK"}
        r = collapse([e(1, 1.0, "a"), e(2, 1.1, "a"), e(3, 1.2, "a"), e(4, 1.3, "b"), e(5, 1.4, "a")])
        self.assertEqual([(x["n"], x.get("repeat")) for x in r], [(1, 3), (4, None), (5, None)])
        self.assertEqual(r[0]["t_last"], 1.2)

    def test_images(self):
        status, vars_ = self.call("GET", "/image/input")
        self.assertEqual(status, 200)
        names = [v["name"] for v in vars_]
        self.assertIn("Master/States.Current", names)
        self.assertEqual(self.call("PUT", "/image/input", {"name": "Master/States.Current", "value": 4})[0], 200)
        self.assertEqual(self.call("PUT", "/image/input", {"name": "nope", "value": 4})[0], 404)


@unittest.skipUnless(__import__("app.wasmhost", fromlist=["x"]).available(), "wasmtime not available")
class BusWebTest(WebTest):
    """Bus file, modules and devices over REST (each change restarts the simulated bus)."""

    def raw(self, method, path, data: bytes):
        req = urllib.request.Request(self.base + BASE + "/api/v1" + path, data=data, method=method,
                                     headers={"Content-Type": "application/octet-stream"})
        try:
            with self.opener.open(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def test_bus_modules_devices(self):
        import base64
        s, b = self.call("GET", "/bus")
        self.assertEqual(s, 200)
        self.assertTrue(b["bus"]["source"].startswith("built-in"), b["bus"]["source"])
        dev = b["modules"]["devices"][0]
        self.assertEqual((dev["module"], dev["status"]), ("soe-servo 1.3.1", "running"))
        self.assertEqual(dev["data"], {"par": "par.par"})

        s, d = self.call("PATCH", "/devices/ctrlX_DRIVE_XCS2_F_H_SoE_", {"settings": {"command_ms": 20}})
        self.assertEqual((s, d["settings"]["command_ms"]), (200, 20))
        s, d = self.call("PATCH", "/devices/ctrlX_DRIVE_XCS2_F_H_SoE_", {"settings": {"command_ms": "fast"}})
        self.assertEqual(s, 400)
        s, d = self.call("GET", "/devices/0/state")
        self.assertEqual((s, d["parameters"]), (200, 1123))

        s, d = self.raw("PUT", "/devices/ctrlX_DRIVE_XCS2_F_H_SoE_/data/par?file=x.txt", b"nope")
        self.assertEqual(s, 400)

        with open(os.path.join(ROOT, "app", "data", "modules", "soe-servo-1.3.1.ecsm"), "rb") as f:
            s, d = self.raw("PUT", "/modules", f.read())
        self.assertEqual((s, d), (200, {"name": "soe-servo", "version": "1.3.1"}))
        s, d = self.raw("PUT", "/modules", b"not a zip")
        self.assertEqual(s, 400)

        # the 3-device bus of 12-10: the XCS2 keeps its module and .par (by name), the others have none
        with open(os.path.join(ROOT, "recordings", "x3-22-1210", "master-22-1210.xml"), "rb") as x:
            eni = base64.b64encode(x.read()).decode()
        s, d = self.call("PUT", "/bus", {"eni_b64": eni})
        self.assertEqual((s, len(d["devices"])), (200, 3))
        self.assertTrue(d["source"].startswith("active configuration"), d["source"])
        self.assertTrue(os.path.exists(os.path.join(web.core.master_cfg_dir, "ethercat.xml")))
        s, b = self.call("GET", "/bus")
        self.assertEqual([x["status"] for x in b["modules"]["devices"]], ["running", "running", "no module"])
        self.assertEqual(web.core.sim.areas["input"]["size"], 240)
        s, d = self.call("PUT", "/bus/source", {"source": "builtin"})
        self.assertEqual((s, len(d["devices"])), (200, 1))
        s, d = self.call("PUT", "/bus/source", {"source": "configuration"})
        self.assertEqual((s, len(d["devices"])), (200, 3))                 # the configured ENI was kept
        s, d = self.call("PUT", "/bus/source", {"source": "builtin"})
        s, d = self.call("DELETE", "/modules/soe-servo")
        self.assertEqual(s, 200)
        s, d = self.call("DELETE", "/modules/soe-servo")
        self.assertEqual(s, 404)                               # the built-in one stays

    def test_permissions_in_the_snap(self):
        os.environ["SNAP_NAME"] = app.NAME
        try:
            s, d = self.call("PUT", "/bus/source", {"source": "builtin"})
            self.assertEqual(s, 403)
            self.assertIn("ecat-sim.web.rw.modules", d["error"])
        finally:
            del os.environ["SNAP_NAME"]



@unittest.skipUnless(__import__("app.wasmhost", fromlist=["x"]).available(), "wasmtime not available")
class EniDownloadTest(unittest.TestCase):
    """An ENI downloaded as I/O Engineering and io-config do it (app/configure.py write_config): master to Init,
    write fieldbus_config, compare the checksums, master to Op - then the bus is the new one, saved where the
    EtherCAT master keeps its configuration."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.dir.name, "activeConfiguration", app.NAME)
        self.core = Core(self.data, FakeBus(), DATA, os.path.join(self.dir.name, "logs"), log=lambda m: None)

    def tearDown(self):
        self.core.stop()
        self.dir.cleanup()

    def test_download(self):
        from app.master import checksum
        sim = self.core.sim
        state = MASTER + "admin/fieldbus_status/master_state"
        with open(os.path.join(ROOT, "recordings", "x3-22-1210", "master-22-1210.xml"), "rb") as f:
            eni = f.read()
        ini = b"[EtherCAT.Master]\r\nCycleTimeUs=4000\r\n"
        cfg = {"request": {"eni": list(eni), "ini": list(ini)}}
        self.assertEqual(sim.write(MASTER + "admin/fieldbus_config", cfg).result, "FAILED")     # not in Init
        self.assertEqual(sim.write(state, {"request": {"newState": "init"}}).result, "OK")
        self.assertEqual(sim.read(state).value, {"response": {"currentState": "init", "requestedState": "init"}})
        v = sim.areas["input"]["vars"]["Master/States.Current"]
        self.assertEqual(shm.get(sim.images["input"], v), 1)
        self.assertEqual(sim.write(MASTER + "admin/fieldbus_config", cfg).result, "OK")
        sums = sim.read(MASTER + "admin/fieldbus_config/checksum").value["response"]["checksums"]
        self.assertEqual(sums[0]["checksum"], checksum(eni))
        self.assertEqual(sim.write(state, {"request": {"newState": "op"}}).result, "OK")
        for _ in range(50):                                   # rebuilt in the background
            if self.core.sim is not sim:
                break
            __import__("time").sleep(0.1)
        self.assertEqual(len(self.core.sim.master.bus.devices), 3)
        self.assertTrue(self.core.eni_source.startswith("active configuration"))
        saved = os.path.join(self.dir.name, "activeConfiguration", "comm.ethercat.master", "config", "ethercatmaster")
        with open(os.path.join(saved, "ethercat.xml"), "rb") as f:
            self.assertEqual(f.read(), eni)
        self.assertEqual(self.core.sim.read(state).value["response"]["currentState"], "op")

    def test_address_mapping_with_an_empty_request(self):
        a = self.core.sim.read(MASTER + "device_access/slave_address_mapping", {"request": {}})
        self.assertEqual(a.result, "OK")
        self.assertEqual(a.value["response"]["AddressMappingEntryList"][0]["address"]["address"], 1001)
