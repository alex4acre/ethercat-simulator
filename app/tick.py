# SPDX-License-Identifier: MIT

"""The bus cycle's trigger from the ctrlX scheduler.

A small helper program (native/tick.cpp, app/ecat-sim-tick) offers a callable "ecat-sim" to the scheduler, which
creates the task "ecatsim" for it: same cycle time as MOTION's task ctrlXAutomation, lower priority, so it runs each
cycle after MOTION wrote the drives' outputs. Every call is one byte in a pipe; the bus cycle waits on it. Without
calls (no helper, scheduler not up, task stopped) the bus cycle runs on its own timer.

Never put the callable in ctrlXAutomation or in this process: a task waits for its callables, also for those in
another process. On the PC bench MOTION's task stood still while the app was frozen, and for good after it was killed;
the switch to Service then hung. See native/tick.cpp.
"""

import os
import select
import subprocess
import threading
import time

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ecat-sim-tick")
TASK = "ecatsim"                             # its task (native/tick.cpp)
POOL_NODE = "scheduler/callables-pool/ecat-sim/description"


class Tick:
    """wait() from the bus cycle's thread; keep() at the start, when the cycle time changes and every few seconds."""

    ANSWER = 15.0                            # seconds the helper may take to register
    RETRY = 10.0                             # seconds between two starts of the helper

    def __init__(self, bus, log=print, helper=HELPER):
        if not os.path.exists(helper):
            raise RuntimeError(f"{helper} is missing")
        self.bus, self.log, self.helper = bus, log, helper
        self.lock = threading.Lock()         # keep() and close()
        self.process = None
        self.cycle_us = None                 # of the task registered for; None: not registered
        self.error = ""
        self.closed = False
        self.count = 0                       # calls since the app started
        self._seen = 0                       # count at the last keep()
        self._retry = 0.0
        self.pipe, self._write_end = os.pipe()           # both stay open: a new helper gets the same pipe
        os.set_blocking(self.pipe, False)

    def wait(self, seconds: float) -> bool:
        """True: the scheduler called (since the last wait); False: not within seconds."""
        if not select.select([self.pipe], [], [], max(seconds, 0))[0]:
            return False
        try:
            self.count += len(os.read(self.pipe, 65536))             # behind: all at once, one bus cycle
        except BlockingIOError:
            return False
        return True

    def keep(self, cycle_us: int | None):
        """Registered for a task of cycle_us (None: not at all), and again after the scheduler was restarted."""
        with self.lock:
            if self.closed:
                return
            if self.process and self.process.poll() is not None:
                self._fail(f"the helper ended ({self.process.returncode})")
                self._drop()
            if not cycle_us:
                if self.cycle_us:
                    self._command("off")
                    self.log("Out of the scheduler")
                self.cycle_us, self.error = None, ""
                return
            called, self._seen = self.count != self._seen, self.count
            if cycle_us == self.cycle_us and (called or self._known()):
                return                       # it is being called, or known and its task just doesn't run
            if self.process is None:
                if time.monotonic() < self._retry:
                    return
                self._retry = time.monotonic() + self.RETRY
                self.process = subprocess.Popen([self.helper, str(self._write_end)], stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, pass_fds=(self._write_end,))
            answer = self._command(f"cycle {cycle_us}")
            if answer == "ok":
                self.cycle_us, self.error = cycle_us, ""
                self.log(f"Registered with the scheduler: task {TASK}, {cycle_us} µs")
            else:
                self.cycle_us = None
                self._fail(answer)

    def _drop(self):
        for f in (self.process.stdin, self.process.stdout):
            try:
                f.close()
            except OSError:
                pass
        self.process = self.cycle_us = None

    def _fail(self, error: str):
        if error != self.error:
            self.log(f"Not called by the scheduler: {error}; trying again")
        self.error = error

    def _command(self, text: str) -> str:
        """The helper's answer, skipping what its libraries print."""
        try:
            self.process.stdin.write(text.encode() + b"\n")
            self.process.stdin.flush()
            out, data, end = self.process.stdout.fileno(), b"", time.monotonic() + self.ANSWER
            while time.monotonic() < end:
                if select.select([out], [], [], 0.5)[0]:
                    chunk = os.read(out, 4096)
                    if not chunk:
                        return "the helper ended"
                    data += chunk
                    for line in data.split(b"\n")[:-1]:
                        line = line.decode(errors="replace").strip()
                        if line == "ok" or line.startswith("SCHED_") or line == "unknown command":
                            return line
            return "no answer from the scheduler"
        except OSError as e:
            return str(e)

    def _known(self) -> bool:
        try:
            self.bus.read(POOL_NODE)
            return True
        except Exception:
            return False

    def close(self):
        """After the bus cycle stopped: the helper takes the callable out of the scheduler and ends."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.process:
                try:
                    self.process.stdin.close()
                    self.process.wait(10)     # not killed: that would leave a dead entry in the scheduler
                    self.process.stdout.close()
                except (OSError, subprocess.TimeoutExpired) as e:
                    self.log(f"The scheduler helper did not end: {e}")
            os.close(self.pipe)
            os.close(self._write_end)


class Pacer:
    """When the next bus cycle starts: at the scheduler's call, or on the own timer while no calls come (or the
    cycle time is set by hand)."""

    MISSED = 0.1                             # seconds without a call (at least 3 cycles) -> own timer; when the
    #                                          scheduler only stalls, MOTION waits too and nothing is lost

    def __init__(self, stop: threading.Event, tick: Tick | None, log=print, now=time.monotonic):
        self.stop, self.tick, self.log, self.now = stop, tick, log, now
        self.trigger = "timer"               # or "scheduler"
        self.next = now()

    def wait(self, cycle_ms: float, use_tick: bool):
        cycle = cycle_ms / 1000.0
        self.next += cycle
        if self.tick is None or not use_tick:
            self._to("timer")
            delay = self.next - self.now()
            if delay > 0:
                self.stop.wait(delay)
            else:
                self.next = self.now()
            return
        limit = self.now() + max(self.MISSED, 3 * cycle) if self.trigger == "scheduler" else self.next
        while not self.stop.is_set():
            left = limit - self.now()
            if self.tick.wait(min(max(left, 0), 0.1)):
                self._to("scheduler")
                self.next = self.now()
                return
            if left <= 0:
                self._to("timer")
                self.next = max(self.next, self.now() - cycle)      # late: go on from now, no burst
                return

    def _to(self, trigger: str):
        if trigger != self.trigger:
            self.trigger = trigger
            self.log("Bus cycle: " + ("called by the scheduler" if trigger == "scheduler" else "own timer"))
