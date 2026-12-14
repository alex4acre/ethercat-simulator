# SPDX-License-Identifier: MIT

"""The three modes (app/core.py set_mode) with a stand-in for the realtime bundle."""

import json
import os
import shutil
import struct
import tempfile
import time
import unittest

from app import rtbundle
from app.core import MASTER_STATE, Core
from app.fake import FakeBus

HERE = os.path.dirname(os.path.abspath(__file__))
RECORDING = os.path.join(os.path.dirname(HERE), "app", "data", "master.jsonl")
IO = ["buscoupler", "DigIn", "Digout", "AnalogIn", "AnalogOut"]
EMPTY = struct.pack("<I", 0)


class FakeRt:
    """Answers every request; modules and devices run nowhere."""

    def __init__(self):
        self.session, self.ops, self.sched, self.setup, self.refuse = 1, [], "off", b"", ""
        self.images = [b""] * 4

    def stats(self, again=False):
        return {"sched": self.sched, "session": 1, "tripped": False, "cycles": len(self.ops), "avg_us": 10, "max_us": 80, "busy": 0, "device_skips": 0}

    def call(self, op, data=b""):
        self.ops.append(op)
        if op == 10:
            self.sched = "ok" if struct.unpack("<I", data)[0] else "off"
        if op == 14:
            self.setup = data
            if self.refuse and len(data) > 8:
                raise rtbundle.ModuleError(self.refuse)
        if op == 17:
            s = json.dumps({"open": True, "bad": 0, "port": "XF10", "error": "", "frames": 7}).encode()
            return struct.pack("<I", len(s)) + s
        if op == 7:
            self.images[data[0]] = data[-struct.unpack_from("<I", data, 5)[0]:]     # no address, no map: the size, then the image
        if op == 9:
            return b"".join(struct.pack("<I", len(i)) + i for i in self.images) + EMPTY
        return EMPTY


class ModeTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = os.path.join(self.tmp.name, "active", "ecat-sim")
        self.eni = os.path.join(self.tmp.name, "active", "comm.ethercat.master", "config", "ethercatmaster", "ethercat.xml")
        os.makedirs(os.path.dirname(self.eni))
        shutil.copy(os.path.join(HERE, "data", "x3-8dev.xml"), self.eni)
        self.bus = FakeBus()
        self.bus.nodes["scheduler/admin/state"] = {"state": "SERVICE"}

    def core(self, **kw):
        c = Core(self.data, self.bus, RECORDING, os.path.join(self.tmp.name, "logs"), log=lambda s: None, **kw)
        self.addCleanup(lambda: c.stop())
        return c

    def test_first_mode(self):
        self.assertEqual(self.core(first_mode="off").mode, "off")
        self.assertEqual(self.core(first_mode="simulated").mode, "off")           # kept

    def test_update_from_before(self):
        os.makedirs(os.path.join(self.tmp.name, "logs"))
        open(os.path.join(self.tmp.name, "logs", "access-20261212-101010.jsonl"), "w").close()
        self.assertEqual(self.core(first_mode="off").mode, "simulated")

    def test_choice(self):
        c = self.core()
        d = {x["name"]: x for x in c.mode_state()["devices"]}
        self.assertEqual([n for n, x in d.items() if x["why_not"]], [])
        self.assertEqual([n for n, x in d.items() if x["drive"]], ["ctrlX_DRIVE_XCS2_F_H_SoE_", "Drive2Sim", "Drive3"])
        for wrong in (["DigIn"], ["Drive3"], [], ["nobody"], "DigIn", [1]):
            with self.assertRaises(ValueError, msg=wrong):
                c.set_mode("hybrid", "XF10", wrong)
        with self.assertRaises(ValueError):
            c.set_mode("hybrid", "XF50", IO)
        with self.assertRaises(ValueError):
            c.set_mode("on")
        self.assertEqual(c.mode, "simulated")
        self.bus.nodes["scheduler/admin/state"] = {"state": "OPERATING"}
        with self.assertRaisesRegex(ValueError, "SERVICE"):
            c.set_mode("off")

    def test_off(self):
        c = self.core()
        c.set_mode("off")
        self.assertIsNone(c.sim.devices)
        self.assertEqual(len(c.bus_state()["devices"]), 8)                         # still shown
        with self.assertRaises(ValueError):
            c.request_state("init")
        with self.assertRaises(ValueError):
            c.put_eni(b"")
        with open(os.path.join(self.data, "config.json")) as f:
            self.assertEqual(json.load(f)["mode"], "off")

    def test_choice_is_kept_next_to_the_module(self):
        os.makedirs(self.data)
        with open(os.path.join(self.data, "devices.json"), "w") as f:
            json.dump({"DigIn": {"settings": {"supply": False}}, "Drive3": {"hybrid": True}}, f)
        c = self.core()
        c.set_mode("off", None, IO)
        with open(os.path.join(self.data, "devices.json")) as f:
            d = json.load(f)
        self.assertEqual(d["DigIn"], {"settings": {"supply": False}, "hybrid": True})
        self.assertNotIn("Drive3", d)
        c.set_mode("simulated")                                                   # the choice stays for the next time
        self.assertEqual(sorted(c.simulated_names()), sorted(IO))

    def test_configuration_changed(self):
        """Hybrid: a new ENI in the master, with other devices: the choice doesn't fit any more, and says so."""
        c = self.core()
        c.set_mode("hybrid", "XF10", IO)
        self.assertEqual(c.mode_state()["error"], "")
        self.bus.nodes[MASTER_STATE] = {"response": {"currentState": "safeop"}}
        self.assertEqual(c.bus_state()["state"], "safeop")                        # the real master's
        self.assertEqual({d["name"]: d["al"] for d in c.bus_state()["devices"]}["DigIn"], 1)
        os.remove(self.eni)
        c.restart("test")
        self.assertIn("no configuration", c.mode_state()["error"])
        c.restart("still")

    def watch(self, c, seconds, frames=True, **state):
        """Every second, as main.py does."""
        for _ in range(seconds):
            self.now += 1
            if frames:
                c.dl.status["hybrid"]["frames"] += 500
            self.bus.nodes[MASTER_STATE] = {"response": {"currentState": "init", "requestedState": "op", **state}}
            c._watch_master()

    def watched(self):
        from unittest import mock
        self.now = time.monotonic()
        p = mock.patch("app.core.time.monotonic", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)
        c, asked = self.core(), []
        c.set_mode("hybrid", "XF10", IO)
        c.dl = type("Dl", (), {"stop": lambda s: None, "status": {"hybrid": {"frames": 0}}})()
        rtbundle.rt = type("Rt", (), {"release_boot": lambda s: asked.append(self.now) or "released"})()
        self.addCleanup(setattr, rtbundle, "rt", None)
        return c, asked

    def test_ctrlx_waits_for_the_line_when_it_starts(self):
        c, asked = self.watched()
        self.watch(c, 20, frames=False)                                           # no line yet
        self.assertEqual(asked, [])
        self.watch(c, 5)
        self.assertEqual(asked, [])
        self.watch(c, 3, currentState="op")
        self.assertEqual(len(asked), 1)                                           # once

    def test_the_wait_ends_without_op(self):
        c, asked = self.watched()
        self.watch(c, 14)
        self.assertEqual(asked, [])
        self.watch(c, 5)
        self.assertEqual(len(asked), 1)

    def test_no_wait_in_the_other_modes(self):
        c, asked = self.watched()
        c.set_mode("off")
        c.dl = None
        c._watch_master()
        self.assertEqual(len(asked), 1)

    def test_master_stuck_in_init(self):
        c, _ = self.watched()
        self.watch(c, 40, frames=False)                                           # a cable that is out is not it
        self.assertFalse(c.mode_state()["master_stuck"])
        self.watch(c, 25)
        self.assertFalse(c.mode_state()["master_stuck"])
        self.watch(c, 10)
        self.assertTrue(c.mode_state()["master_stuck"])
        self.watch(c, 1, currentState="preop")
        self.assertFalse(c.mode_state()["master_stuck"])
        self.watch(c, 40, requestedState="init")                                  # somebody wants it so
        self.assertFalse(c.mode_state()["master_stuck"])

    def hybrid_nodes(self, c):
        rt = rtbundle.rt = FakeRt()
        self.addCleanup(setattr, rtbundle, "rt", None)
        n = rtbundle.Hybrid.__new__(rtbundle.Hybrid)                              # without the Data Layer library
        n.sim, n.log, n.bus, n.cycle_ms, n.lost, n.port = c.sim, lambda s: None, self.bus, 4.0, False, "XF10"
        n._armed_us, n._offered, n._cycles, n._next_try, n.line, n._thread, n.areas, n.nodes = 0, 0.0, 0, 0.0, None, None, {}, {}
        n.type_variants, n._stop = {}, __import__("threading").Event()
        n.status = {"trigger_error": "", "watchdog": "", "rt_error": "", "hybrid": {"port": "XF10", "open": False, "error": "", "frames": 0}, "areas": {}}
        return n, rt

    def test_start_on_the_bundle(self):
        c = self.core()
        c.set_mode("hybrid", "XF10", IO)
        n, rt = self.hybrid_nodes(c)
        c.sim.devices.close()
        c.sim.devices.loop = None
        for k in list(c.sim.areas):
            if k not in ("input", "output"):
                del c.sim.areas[k]
        n._create_areas()
        rt.refuse = "XF10: no such port"
        n._run()
        self.assertEqual((n.status["hybrid"]["open"], n.status["hybrid"]["error"]), (False, "XF10: no such port"))
        size, = struct.unpack_from("<I", rt.setup)
        self.assertEqual((rt.setup[4:4 + size], struct.unpack_from("<II", rt.setup, 4 + size)), (b"XF10", (2, 5)))   # devices every 2 ticks of 2 ms, 5 chips
        rt.refuse, n._retry = "", 0.0
        end = time.monotonic() + 5
        while not n.status["hybrid"].get("frames") and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual((n.status["hybrid"]["open"], n.status["hybrid"]["al"]), (True, dict.fromkeys(IO, 1)))
        self.assertEqual((n.task_us(), n.WATCHDOG_LIMIT), (2000, 50))                # a cycle that hangs is ended after 100 ms
        n._stop.set()
        n.line.stop()
        n._thread.join(5)


if __name__ == "__main__":
    unittest.main()
