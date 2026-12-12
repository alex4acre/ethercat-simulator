# SPDX-License-Identifier: MIT

"""The machine side of the simulated devices: what is wired to their terminals on a real machine.

  fieldbuses/simulation/machine/instances/ecatsim/realtime_data/
    input    ("from_devices") the devices' outputs to the machine (I/O outputs, drive position, ...): the PLC reads it
    output   ("to_devices")   the machine's signals to the devices (I/O inputs, drive torque, ...): the PLC writes it

The address, the area names and the references of the variables have the form of the EtherCAT master's, meant to make
PLC Engineering show one module per device (0.5.0 had them below ecat-sim/realtime_data: one block without modules).

Each module says which terminals its device has (export terminals(), app/wasmhost.py); variables are named
"<device>/<terminal>". The app only carries the values: no logic between them. Single values are also Data Layer nodes
below .../data, like the master's.
"""

import json
import zlib

from app import shm

BASE = "fieldbuses/simulation/machine/instances/ecatsim/realtime_data/"
ADDRESS = {"from_devices": BASE + "input", "to_devices": BASE + "output"}
VALID = "Simulator/Valid"         # in from_devices: process data is exchanged (the master in SafeOp or Op)
SIDES = {"from_devices": "from", "to_devices": "to"}


def areas(devices: list) -> tuple:
    """devices: (device name, Instance.terms) in bus order -> (areas in Sim's form, {side: [offset per device]}).
    Every device starts on an 8 byte boundary. An area without variables is left out."""
    out, offsets = {}, {}
    used = any(terms for _, terms in devices)
    for area, side in SIDES.items():
        size, rows, offs = 0, [], []
        if used and side == "from":
            size = 8
            rows.append({"name": VALID, "bitoffset": 0, "bitsize": 1, "type": "types/plc/bit", "metadata": _meta(
                {"description": "The simulator exchanges process data (EtherCAT master in SafeOp or Op)"}, write=False)})
        for name, terms in devices:
            t = terms.get(side)
            offs.append(size)
            if not t:
                continue
            for v in t["vars"]:
                rows.append({"name": f"{name}/{v['name']}", "bitoffset": size * 8 + v["bitoffset"], "bitsize": v["bitsize"],
                             "type": v.get("type") or "types/plc/byte",
                             "metadata": _meta(v, write=side == "to")})
            size += (t["len"] + 7) // 8 * 8
        offsets[side] = offs
        if not rows:
            continue
        rows.sort(key=lambda r: r["name"])
        m = {"variables": rows, "revision": 0, "disableInputImage": False}
        m["revision"] = zlib.crc32(json.dumps([size, rows], sort_keys=True).encode()) & 0x7FFFFFFF or 1
        out[area] = {"base": ADDRESS[area], "size": size, "type": shm.OUTPUT if side == "to" else shm.INPUT,
                     "vars": {r["name"]: r for r in rows}, "revision": m["revision"], "map_json": m}
    return out, offsets


def _meta(v: dict, write: bool) -> dict:
    return {"nodeClass": "Variable",
            "operations": {"read": True, "write": write, "create": False, "delete": False, "browse": False},
            "description": str(v.get("description") or ""), "descriptionUrl": "", "displayName": "",
            "displayFormat": "Auto", "unit": str(v.get("unit") or ""),
            "references": [{"type": "memberVariableNames", "targetAddress": ""},
                           {"type": "validRealtimeAddress", "targetAddress": ADDRESS["from_devices"]},
                           {"type": "validRealtimeVariableNames", "targetAddress": VALID}]}


def nodes(all_areas: dict) -> dict:
    """The Data Layer nodes of the machine side's single values: path -> node (Sim.nodes form)."""
    from app.master import area_nodes
    out = {}
    for area in SIDES:
        if area in all_areas:
            a = all_areas[area]
            out.update(area_nodes(a["base"], a["map_json"]["variables"], root=True))
    return out
