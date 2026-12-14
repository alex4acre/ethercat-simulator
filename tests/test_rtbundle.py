# SPDX-License-Identifier: MIT

"""The app's side of the realtime bundle (app/rtbundle.py) against a stand-in that answers like native/bundle/rt.cpp."""

import os
import struct
import unittest

from app import rtbundle
from app.fake import FakeBus
from app.rtbundle import PROPERTIES, WATCHDOG, Nodes, patches


class FakeRt:
    """The scheduler requests (10, 13) and the statistics."""

    def __init__(self):
        self.session, self.calls = 1, []
        self.st = {"sched": "off", "session": 1, "tripped": False, "cycles": 0, "avg_us": 12.34, "max_us": 80, "busy": 0, "device_skips": 0}

    def stats(self):
        return dict(self.st)

    def call(self, op, data=b""):
        self.calls.append((op, struct.unpack("<I", data)[0]))
        if op == 10:
            self.st["sched"] = "ok"
        if op == 13:
            self.st["tripped"] = False
        return b""


def nodes(bus):
    n = Nodes.__new__(Nodes)                     # without the Data Layer library
    n.lines = []
    n.log, n.bus, n.cycle_ms, n.lost = n.lines.append, bus, 4.0, False
    n._armed_us, n._offered, n._cycles, n._next_try, n._late = 0, 0.0, 0, 0.0, 0
    n.status = {"trigger_error": "", "watchdog": ""}
    return n


class RtBundleTest(unittest.TestCase):

    def setUp(self):
        self.rt = rtbundle.rt = FakeRt()
        self.addCleanup(setattr, rtbundle, "rt", None)
        r = WATCHDOG + "/cyclic/error-reaction/"
        self.bus = FakeBus({PROPERTIES: {"name": "ecatsim", "cycletime": 20000}, WATCHDOG: {"type": "NONE"}, r + "error-class": {"type": "F6"},
                            r + "configuration": {"type": "DISABLE"}, r + "max-consecutive-errors": 1})
        self.bus.create = self.bus.nodes.__setitem__           # as the scheduler: the node is there then
        self.n = nodes(self.bus)

    def check(self, **st):
        self.rt.st.update(st)
        self.n._check(self.rt.stats())

    def test_task(self):
        self.bus.nodes["scheduler/admin/state"] = {"state": "SERVICE"}
        self.check()                                           # offered; it does nothing yet
        self.assertEqual(self.rt.calls, [(10, 4000)])
        self.assertEqual(self.n.status["trigger"], "stopped")
        self.check(cycles=250)                                 # the watchdog is set and read back, then it is armed
        self.assertEqual(self.bus.nodes[WATCHDOG + "/cyclic/error-reaction/max-consecutive-errors"], Nodes.WATCHDOG_LIMIT)
        self.assertEqual(self.bus.nodes[WATCHDOG + "/cyclic/error-reaction/configuration"], {"type": "CONTINUE"})     # a late cycle must not stop it
        self.assertEqual(self.bus.nodes[PROPERTIES], {"name": "ecatsim", "cycletime": 4000})
        self.assertEqual(self.rt.calls[1:], [(13, 4000)])
        self.assertEqual((self.n.status["trigger"], self.n.status["watchdog"], self.n.status["avg_us"]), ("scheduler", "on", 12.3))
        self.n.cycle_ms = 2.0                                  # a setting of the task, not offered again; only in SERVICE
        self.bus.nodes["scheduler/admin/state"] = {"state": "OPERATING"}
        self.check(cycles=400)
        self.assertEqual((self.bus.nodes[PROPERTIES]["cycletime"], self.rt.calls[-1]), (4000, (13, 4000)))
        self.assertIn("SERVICE", self.n.status["trigger_error"])
        self.bus.nodes["scheduler/admin/state"] = {"state": "SERVICE"}
        self.check(cycles=500)
        self.assertEqual(self.n.status["trigger_error"], "")
        self.assertEqual(self.bus.nodes[PROPERTIES]["cycletime"], 2000)
        self.assertEqual([c for c in self.rt.calls if c[0] == 10], [(10, 4000)])
        self.assertEqual(self.rt.calls[-1], (13, 2000))
        self.check()                                           # the scheduler is in Service
        self.assertEqual(self.n.status["trigger"], "stopped")

    def test_no_watchdog_no_start(self):
        """The rule: nothing runs in the scheduler without a watchdog that was read back."""
        self.check()
        real = self.bus.write
        self.bus.write = lambda path, v: None if path.endswith("max-consecutive-errors") else real(path, v)     # accepted, not stored
        self.check()
        self.assertEqual([c[0] for c in self.rt.calls], [10])
        self.assertIn("watchdog", self.n.status["trigger_error"])
        self.assertIn("not set", self.n.status["watchdog"])

    def test_tripped(self):
        self.bus.nodes["scheduler/admin/state"] = {"state": "SERVICE"}
        self.check()
        self.check(cycles=5)
        self.check(cycles=9, tripped=True)
        self.check(cycles=18)
        self.assertTrue(self.n.status["tripped"])
        self.assertEqual(sum("stopped" in s for s in self.n.lines), 1)
        self.n.arm()
        self.check(cycles=27)
        self.assertFalse(self.n.status["tripped"])

    def test_halted(self):
        """A cycle hung and the watchdog stopped the task: said once, with the place, until the error is reset."""
        state = self.bus.nodes["scheduler/admin/state"] = {"state": "SERVICE"}
        self.check()
        self.check(cycles=5)
        self.bus.nodes[rtbundle.ERRORS] = 3                    # late cycles, then SERVICE: nothing is wrong
        self.check()
        self.assertEqual(self.n.status["halted"], "")
        state["state"] = "OPERATING"
        self.check()                                           # not running yet, the late cycles still counted
        self.assertEqual(self.n.status["halted"], "")
        self.bus.nodes[rtbundle.ERRORS] = late = Nodes.WATCHDOG_LIMIT + 50      # single ones over the weeks: they add up
        self.check(cycles=9)
        self.check()
        self.assertEqual(self.n.status["halted"], "")
        self.bus.nodes[rtbundle.ERRORS] = late + Nodes.WATCHDOG_LIMIT + 1
        self.rt.trace = lambda: {"step": 7, "index": 1, "tick": 4711}
        self.check()
        self.check()
        self.assertIn("in the module of device 2 (cycle 4711)", self.n.status["halted"])
        self.assertEqual(sum("watchdog stopped" in s for s in self.n.lines), 1)
        state["state"] = "SERVICE"
        self.check()
        self.assertTrue(self.n.status["halted"])
        self.bus.nodes[rtbundle.ERRORS] = 0
        self.check()
        self.assertEqual(self.n.status["halted"], "")
        self.assertIn("4711", self.n.status["last_halt"])

    def test_hangs(self):
        self.rt.trace = lambda: {"step": 4, "index": 0, "tick": 9, "age_us": 900}
        self.n._hangs()
        self.assertFalse(self.n.status.get("halted"))
        self.rt.trace = lambda: {"step": 4, "index": 0, "tick": 9, "age_us": 2000000}
        self.n._hangs()
        self.n._hangs()
        self.assertIn("sending frame 1 (cycle 9)", self.n.status["halted"])
        self.assertEqual(len(self.n.lines), 1)

    def test_refused(self):
        self.check(sched="failed 7")
        self.assertIn("failed 7", self.n.status["trigger_error"])
        self.rt.st["sched"] = "failed 7"
        n = len(self.rt.calls)
        self.check()                                           # not every second
        self.assertEqual(len(self.rt.calls), n)

    def test_automation_core_restarted(self):
        with self.assertRaises(rtbundle.ModuleError):
            self.check(session=2)
        self.assertTrue(self.n.lost)

    def test_the_area_nodes_are_the_librarys(self):
        """The recording has the real master's map and info nodes: served by the app, MOTION read the recorded map
        (0.6.0 on the X3: DL_RT_INVALIDMEMORYMAP)."""
        from app.recording import Recording
        from app.sim import RT, Sim
        data = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "data", "master.jsonl")
        sim = Sim(Recording(data), None)
        self.assertIn(RT + "input/map", sim.nodes)
        sim.rec.types = {}
        n, paths, areas = self.n, [], []
        n.sim, n.areas, n.type_variants, n.Result = sim, {}, {}, type("R", (), {"OK": 0})
        n.status.update(types=0, nodes=0, areas={})
        n._register = lambda p: paths.append(p) or 0
        n._run = lambda: None
        self.rt.call = lambda op, data=b"": areas.append(op)
        for a in sim.areas.values():
            a["map_fbs"] = b"map"
        n.start()
        self.assertEqual(areas, [7] * len(sim.areas))
        self.assertIn(RT + "input/data", paths)
        self.assertFalse([p for p in paths if p.startswith((RT + "input/map", RT + "input/info", RT + "output/map", RT + "output/info"))])

    def test_patches(self):
        self.assertEqual(patches(b"abcdef", b"aXXdeY"), [(1, b"XX"), (5, b"Y")])
        self.assertEqual(patches(b"abc", b"abc"), [])


if __name__ == "__main__":
    unittest.main()
