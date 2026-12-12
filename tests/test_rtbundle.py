# SPDX-License-Identifier: MIT

"""The app's side of the realtime bundle (app/rtbundle.py) against a stand-in that answers like native/bundle/rt.cpp."""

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
    n._task_us, n._cycles, n._next_try = None, 0, 0.0
    n.status = {"trigger_error": "", "watchdog": ""}
    return n


class RtBundleTest(unittest.TestCase):

    def setUp(self):
        self.rt = rtbundle.rt = FakeRt()
        self.addCleanup(setattr, rtbundle, "rt", None)
        r = WATCHDOG + "/cyclic/error-reaction/"
        self.bus = FakeBus({PROPERTIES: {"name": "ecatsim", "cycletime": 20000}, WATCHDOG: {"type": "NONE"}, r + "error-class": {"type": "F6"},
                            r + "configuration": {"type": "CONTINUE"}, r + "max-consecutive-errors": 1})
        self.n = nodes(self.bus)

    def check(self, **st):
        self.rt.st.update(st)
        self.n._check(self.rt.stats())

    def test_task(self):
        self.check()                                           # offered, after the watchdog of a task left from before
        self.assertEqual(self.rt.calls, [(13, 4000), (10, 4000)])
        self.assertEqual(self.bus.nodes[WATCHDOG + "/cyclic/error-reaction/max-consecutive-errors"], rtbundle.WATCHDOG_LIMIT)
        self.assertEqual(self.n.status["trigger"], "stopped")
        self.check(cycles=250)
        self.assertEqual(self.bus.nodes[PROPERTIES], {"name": "ecatsim", "cycletime": 4000})
        self.assertEqual((self.n.status["trigger"], self.n.status["watchdog"], self.n.status["avg_us"]), ("scheduler", "on", 12.3))
        self.n.cycle_ms = 2.0                                  # a setting of the task, not offered again
        self.check(cycles=500)
        self.assertEqual(self.bus.nodes[PROPERTIES]["cycletime"], 2000)
        self.assertEqual([c for c in self.rt.calls if c[0] == 10], [(10, 4000)])
        self.assertEqual(self.rt.calls[-1], (13, 2000))
        self.check()                                           # the scheduler is in Service
        self.assertEqual(self.n.status["trigger"], "stopped")

    def test_tripped(self):
        self.check()
        self.check(cycles=5)
        self.check(cycles=9, tripped=True)
        self.check(cycles=18)
        self.assertTrue(self.n.status["tripped"])
        self.assertEqual(sum("stopped" in s for s in self.n.lines), 1)
        self.n.arm()
        self.check(cycles=27)
        self.assertFalse(self.n.status["tripped"])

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

    def test_patches(self):
        self.assertEqual(patches(b"abcdef", b"aXXdeY"), [(1, b"XX"), (5, b"Y")])
        self.assertEqual(patches(b"abc", b"abc"), [])


if __name__ == "__main__":
    unittest.main()
