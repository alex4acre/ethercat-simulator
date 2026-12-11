# SPDX-License-Identifier: MIT

"""The master's answers built from an ENI (app/master.py) against what the real ctrlX EtherCAT master answered for
the same ENI on the X3 at .22: bus A = 3 devices (2026-12-10), bus B = XCS2 only (2026-12-11).
Known difference: the layout revision number (the real master's own hash)."""

import json
import os
import unittest

from app.eni import Bus
from app.master import Master

REC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recordings")
BUSES = {
    "A": ("x3-22-1210/master-22-1210", "x3-22-1210/dl.jsonl", ["x3-22-1211/args.txt", "x3-22-1211/args-2.txt"]),
    "B": ("x3-22-1211b/master-22-1211", "x3-22-1211b/dl.jsonl", ["x3-22-1211b/args.txt", "x3-22-1211b/args-2.txt"]),
}


def diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        out = [f"{path}.{k}: only one side" for k in set(a) ^ set(b)]
        for k in set(a) & set(b):
            out += diff(a[k], b[k], f"{path}.{k}")
        return out
    if isinstance(a, list) and isinstance(b, list):
        out = [f"{path}: length {len(a)} vs {len(b)}"] if len(a) != len(b) else []
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [f"{path}: {a!r} vs recorded {b!r}"]


def load(bus):
    eni, dl, args = BUSES[bus]
    with open(os.path.join(REC, eni + ".xml"), "rb") as x, open(os.path.join(REC, eni + ".ini"), "rb") as i:
        master = Master(Bus.parse(x.read(), i.read()))
    nodes = {}
    with open(os.path.join(REC, dl)) as f:
        for line in f:
            d = json.loads(line)
            nodes[d["path"]] = d.get("json_value")
    calls = []
    for name in args:
        with open(os.path.join(REC, name)) as f:
            for line in f:
                d = json.loads(line)
                if d["code"] == 200:
                    body = d["body"] if isinstance(d["body"], dict) else json.loads(d["body"])
                    calls.append((d["call"], d["request"], body["value"]["response"]))
    return master, nodes, calls


class MasterFromEni(unittest.TestCase):

    def check_bus(self, bus, n_devices):
        master, nodes, calls = load(bus)
        self.assertEqual(len(master.bus.devices), n_devices)
        for area in ("input", "output"):
            info = next(v for p, v in nodes.items() if p.endswith(f"realtime_data/{area}/info"))
            self.assertEqual(info["sizeBytes"], master.in_size if area == "input" else master.out_size)
            rec = next(v for p, v in nodes.items() if p.endswith(f"realtime_data/{area}/map"))
            gen = master.memory_map(area)
            self.assertEqual([d for d in diff(gen, rec, area) if not d.startswith(f"{area}.revision")], [])
        checked = 0
        for call, req, rec in calls:
            a = req.get("addressedRequest", req)
            dev = master.bus.device_by_addr(a.get("address")) if a.get("addressType") == "fixedphysical" else None
            if not dev:
                continue
            if call.endswith("slave_config_info"):
                gen = master.slave_config_info(dev)
            elif call.endswith("slave_variables/config_info"):
                gen = master.slave_variables(dev, req["varType"])
            else:
                continue
            self.assertEqual(diff(gen, rec, f"{call} {dev.phys_addr}"), [])
            checked += 1
        self.assertGreaterEqual(checked, 3 * n_devices)

    def test_bus_a_three_devices(self):
        self.check_bus("A", 3)

    def test_bus_b_xcs2_only(self):
        self.check_bus("B", 1)

    def test_master_nodes(self):
        for bus in "AB":
            master, nodes, _ = load(bus)
            for sub, value in master.master_nodes().items():
                rec = next(v for p, v in nodes.items() if p.endswith("ethercatmaster/" + sub))
                self.assertEqual(diff(value, rec, sub), [])

    def test_online_info(self):
        """Bus A as the master read it; physical values (ESC, link state, delays) and the device's own revision
        may differ."""
        master, _, _ = load("A")
        physical = ("escType", "escRevision", "escBuild", "escFeatures", "dlStatus", "portState", "slaveDelay",
                    "propagationDelay", "revisionNumber")
        with open(os.path.join(REC, "x3-22-1210/online-info.txt")) as f:
            for line in f:
                d = json.loads(line)
                if d.get("code") != 200:
                    continue
                rec = json.loads(d["body"])["value"]["response"]
                gen = master.slave_online_info(master.bus.devices[d["position"]])
                self.assertEqual([x for x in diff(gen, rec) if x.split(":")[0].split(".")[-1] not in physical], [])

    def test_checksum(self):
        master, nodes, _ = load("B")
        self.assertEqual(master.checksums()[0]["checksum"], [130, 122, 95, 132])

    def test_port_descriptor(self):
        self.assertEqual(Master.port_descriptor("YY"), 15)
        self.assertEqual(Master.port_descriptor("YYY"), 63)
        self.assertEqual(Master.port_descriptor("KK"), 10)


if __name__ == "__main__":
    unittest.main()
