# SPDX-License-Identifier: MIT

"""The machine side of the simulated devices: what is wired to their terminals on a real machine.

  ecat-sim/realtime_data/from_devices   the devices' outputs to the machine (I/O outputs, drive position, ...);
                                        the PLC or any other user reads it
  ecat-sim/realtime_data/to_devices     the machine's signals to the devices (I/O inputs, drive torque, ...);
                                        the PLC or any other user writes it

Each module says which terminals its device has (export terminals(), app/wasmhost.py); variables are named
"<device>/<terminal>". The app only carries the values: no logic between them. Single values are also Data Layer nodes
below .../data, like the master's.
"""

import json
import zlib

from app import shm

BASE = "ecat-sim/realtime_data/"
SIDES = {"from_devices": "from", "to_devices": "to"}


def areas(devices: list) -> tuple:
    """devices: (device name, Instance.terms) in bus order -> (areas in Sim's form, {side: [offset per device]}).
    Every device starts on an 8 byte boundary. An area without variables is left out."""
    out, offsets = {}, {}
    for area, side in SIDES.items():
        size, rows, offs = 0, [], []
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
        out[area] = {"base": BASE + area, "size": size, "type": shm.OUTPUT if side == "to" else shm.INPUT,
                     "vars": {r["name"]: r for r in rows}, "revision": m["revision"], "map_json": m}
    return out, offsets


def _meta(v: dict, write: bool) -> dict:
    return {"nodeClass": "Variable",
            "operations": {"read": True, "write": write, "create": False, "delete": False, "browse": False},
            "description": str(v.get("description") or ""), "descriptionUrl": "", "displayName": "",
            "displayFormat": "Auto", "unit": str(v.get("unit") or ""), "references": []}


def nodes(all_areas: dict) -> dict:
    """The Data Layer nodes of the machine side's single values: path -> node (Sim.nodes form)."""
    from app.master import area_nodes
    out = {}
    for area in SIDES:
        if area in all_areas:
            a = all_areas[area]
            out.update(area_nodes(a["base"], a["map_json"]["variables"], root=True))
    return out
