# SPDX-License-Identifier: MIT

"""The simulated ctrlX of ecat-sim (ECAT_SIM_FAKE=1 and the unit tests).

The app only needs the client bus for its own state; the simulated master itself is app/sim.py.
demo_accesses() fills the access log with what an axis profile might do, so the page has something to show.
"""

from app.framework import fakebus
from app.sim import MASTER, RT

NODES = {"system/typeplate": {"typePlateType": "ctrlXCORE", "typeCode": "COREX-C-X3"},
         "scheduler/tasks/ctrlXAutomation/properties": {"cycletime": 4000}}


class FakeBus(fakebus.FakeBus):

    def __init__(self, nodes: dict = None):
        super().__init__(NODES if nodes is None else nodes)


def demo_accesses(sim):
    sim.read(MASTER + "admin/fieldbus_status/master_state")
    sim.read(MASTER + "device_access/slave_online_info", {"request": {"addressType": "autoincrement", "address": 0}})
    for idn in (76, 77, 78, 79, 17, 0x8000 + 4000):
        sim.read(MASTER + "device_access/soe/parameter", {"request": {
            "addressType": "autoincrement", "address": 0, "driveNumber": 0, "elementFlags": "value", "idn": idn,
            "maxLength": 1024}})
    sim.write(MASTER + "device_access/soe/parameter", {"request": {
        "addressType": "autoincrement", "address": 0, "driveNumber": 0, "elementFlags": "value", "idn": 326,
        "data": [1, 0, 0, 0]}})
    sim.read(MASTER + "not/recorded")
    out = sim.image("output")
    new = bytearray(out)
    first = min(sim.areas["output"]["vars"].values(), key=lambda v: v["bitoffset"])
    new[first["bitoffset"] // 8] ^= 0x06
    sim.log("rt-output", RT + "output", {n: {"from": a, "to": b} for n, (a, b) in sim.output_changes(out, bytes(new)).items()})
    sim.set_image("output", bytes(new))
