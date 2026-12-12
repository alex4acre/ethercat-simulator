# SPDX-License-Identifier: MIT

"""The scheduler trigger (app/tick.py) with a helper that only speaks the protocol of native/tick.cpp."""

import os
import stat
import sys
import tempfile
import threading
import time
import unittest

from app.fake import FakeBus
from app.tick import POOL_NODE, PROPERTIES, WATCHDOG, Pacer, Tick

HELPER = f"""#!{sys.executable}
import os, sys, threading, time
fd, run = int(sys.argv[1]), [0]
def ticks():
    while True:
        time.sleep(0.002)
        if run[0]:
            os.write(fd, b"1")
threading.Thread(target=ticks, daemon=True).start()
print("System architecture: something a library prints", flush=True)
for line in sys.stdin:
    if line.startswith("cycle 666"):
        print("SCHED_E_UNSUPPORTED", flush=True)
    elif line.startswith("cycle 13"):
        os._exit(1)
    else:
        run[0] = line.startswith("cycle")
        print("ok", flush=True)
"""


class TickTest(unittest.TestCase):

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "helper")
        with open(path, "w") as f:
            f.write(HELPER)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        self.lines = []
        self.bus = FakeBus({PROPERTIES: {"name": "ecatsim", "cycletime": 20000}})
        self.tick = Tick(self.bus, log=self.lines.append, helper=path)
        self.tick.RETRY = self.tick.TASK_WAIT = 0.0
        self.addCleanup(self.tick.close)

    def test_register_wait_off(self):
        self.assertFalse(self.tick.wait(0.01))
        self.tick.keep(2000)
        self.assertEqual((self.tick.cycle_us, self.tick.error), (2000, ""))
        self.assertTrue(self.tick.wait(1))
        time.sleep(0.05)                                       # the simulator behind: one wake-up, not a burst
        self.assertTrue(self.tick.wait(0))
        self.assertGreater(self.tick.count, 5)
        self.assertEqual(self.bus.nodes[PROPERTIES], {"name": "ecatsim", "cycletime": 2000})     # a kept task
        self.tick.keep(None)
        self.tick.wait(0)
        self.assertFalse(self.tick.wait(0.05))
        self.tick.keep(4000)                                   # and in again
        self.assertTrue(self.tick.wait(1))

    def test_registers_again_only_when_unknown(self):
        self.tick.keep(2000)
        process, n = self.tick.process, len(self.lines)
        self.tick.wait(1)
        self.tick.keep(2000)                                   # called since: left alone
        self.assertEqual(len(self.lines), n)
        self.bus.nodes[POOL_NODE] = ["known"]
        self.tick.keep(2000)                                   # not called, but known
        self.assertEqual(len(self.lines), n)
        del self.bus.nodes[POOL_NODE]
        self.tick.keep(2000)                                   # the scheduler was restarted
        self.assertEqual(len(self.lines), n + 1)
        self.assertIs(self.tick.process, process)

    def test_refused_and_helper_lost(self):
        self.tick.keep(666)
        self.tick.keep(666)
        self.assertEqual((self.tick.cycle_us, self.tick.error), (None, "SCHED_E_UNSUPPORTED"))
        self.assertEqual(sum("SCHED_E" in s for s in self.lines), 1)            # logged once
        self.tick.keep(13)                                     # the helper ends
        self.assertIsNone(self.tick.cycle_us)
        self.tick.process.wait(5)
        self.tick.keep(2000)                                   # a new one
        self.assertEqual((self.tick.cycle_us, self.tick.error), (2000, ""))
        self.assertTrue(self.tick.wait(1))

    def test_task_not_settable(self):
        del self.bus.nodes[PROPERTIES]
        self.tick.keep(2000)
        self.assertIsNone(self.tick.cycle_us)                  # out again: own timer
        self.assertIn("cycle time of the task", self.tick.error)

    def test_watchdog(self):
        r = WATCHDOG + "/cyclic/error-reaction/"
        self.tick.keep(2000)
        self.assertTrue(self.tick.watchdog.startswith("not set"))               # runs without one, but says so
        self.assertEqual(self.tick.cycle_us, 2000)
        self.tick.keep(None)
        self.bus.nodes.update({WATCHDOG: {"type": "NONE"}, r + "error-class": {"type": "F6"}, POOL_NODE: ["known"],
                               r + "configuration": {"type": "CONTINUE"}, r + "max-consecutive-errors": 10,
                               WATCHDOG + "/cyclic/error-count": 0})
        self.tick.keep(2000)
        self.assertEqual(self.tick.watchdog, "on")
        self.assertEqual(self.bus.created, [(WATCHDOG, {"type": "CYCLE"})])
        self.assertEqual([self.bus.nodes[r + k] for k in ("error-class", "configuration", "max-consecutive-errors")],
                         [{"type": "F0"}, {"type": "DISABLE"}, 1])
        self.bus.nodes[WATCHDOG + "/cyclic/error-count"] = 1
        n = len(self.lines)
        self.tick.keep(2000)
        self.tick.keep(2000)                                   # stays off, said once
        self.assertEqual((self.tick.watchdog, len(self.lines)), ("tripped", n + 1))
        self.bus.nodes[WATCHDOG + "/cyclic/error-count"] = 0
        self.tick.keep(None)                                   # "automatic" entered again (core.update_config)
        self.tick.keep(2000)
        self.assertEqual(self.tick.watchdog, "on")

    def test_close_ends_the_helper(self):
        self.tick.keep(2000)
        process = self.tick.process
        self.tick.close()
        self.assertEqual(process.returncode, 0)
        self.tick.keep(2000)                                   # late timer call: ignored

    def test_pacer(self):
        stop = threading.Event()
        pacer = Pacer(stop, self.tick, log=self.lines.append)
        t = time.monotonic()
        for _ in range(5):
            pacer.wait(10, True)                               # no calls yet: own timer, right rate
        self.assertAlmostEqual(time.monotonic() - t, 0.05, delta=0.03)
        self.assertEqual(pacer.trigger, "timer")
        self.tick.keep(2000)
        t = time.monotonic()
        for _ in range(5):
            pacer.wait(100, True)                              # called every 2 ms: doesn't wait for its own 100 ms
        self.assertLess(time.monotonic() - t, 0.1)
        self.assertEqual(pacer.trigger, "scheduler")
        self.tick.keep(None)
        for _ in range(3):
            pacer.wait(2, True)                                # calls stopped: back to the own timer
        self.assertEqual(pacer.trigger, "timer")
        self.tick.keep(2000)
        pacer.wait(2, True)
        pacer.wait(2, False)                                   # a number set by hand
        self.assertEqual(pacer.trigger, "timer")
        stop.set()
        t = time.monotonic()
        pacer.wait(100, True)
        self.assertLess(time.monotonic() - t, 0.15)
        pacer2 = Pacer(threading.Event(), None)                # no helper in the snap
        pacer2.wait(2, True)
        self.assertEqual(pacer2.trigger, "timer")


if __name__ == "__main__":
    unittest.main()
