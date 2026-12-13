#!/usr/bin/env python3
# SPDX-License-Identifier: MIT

"""Checks the simulated master against the REAL ctrlX Data Layer library with a local broker (no ctrlX needed):
types, nodes, reads with arguments (SoE), writes, the catch-all, both realtime areas and the cyclic copy.
Needs Ubuntu 24.04 (the library needs GLIBCXX_3.4.31):

    DL_CONTAINER=smtest ctrlx-baseline/tools/dl_container.sh check <app folder>
"""

import ctypes
import json
import os
import re
import sys
import tempfile
import time

import ctrlxdatalayer
from ctrlxdatalayer.variant import Result, Variant

# wasmtime for the device modules: the unzipped wheel the unit tests use (the snap bundles its own)
_dev = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".dev", "wasmtime-x86_64")
if os.path.isdir(_dev):
    sys.path.insert(0, _dev)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import app  # noqa: E402
from app.core import Core  # noqa: E402
from app.framework.bus import BusError, DatalayerBus  # noqa: E402
from app.framework.provider import NodeRegistry  # noqa: E402
from app.provider import register  # noqa: E402
from app.sim import MASTER, RT  # noqa: E402

failures = []
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "app", "data", "master.jsonl")


def check(cond, text):
    print(("ok   " if cond else "FAIL ") + text, flush=True)
    if not cond:
        failures.append(text)


def check_coe(core, bus):
    """CoE of an I/O device through the Data Layer, as io-config asks for it (tests/test_coe.py has the details)."""
    from tests.test_coe import entry, esi
    coe, name = MASTER + "device_access/coe/", "XB_EC_12"
    dev = next(d for d in core.sim.master.bus.devices if d.name == name)
    addr = {"addressType": "autoincrement", "address": -dev.position & 0xFFFF}
    try:
        bus.read_args(coe + "object_dictionary_list", {"request": dict(addr, listType="all", maxElements=4096)})
        check(False, "no CoE without an object dictionary")
    except BusError as e:
        check(True, f"no CoE without an object dictionary: {e}")
    info = core.put_device_data(name, "coe", "xb.xml", esi(dev.identity["productCode"], dev.identity["revisionNumber"]))
    check(info["status"] == "running" and not info["data_errors"], f"ESI in use: {info['data_info']}")
    for _ in range(60):
        if core.dl is not None and core.dl.status["areas"].get("input"):
            break
        time.sleep(0.1)
    time.sleep(1.0)
    r = bus.read_args(coe + "object_dictionary_list", {"request": dict(addr, listType="all", maxElements=4096)})["response"]["indices"]
    check(len(r) == 9 and r[0] == 0x1000, f"object list: {[hex(i) for i in r]}")
    r = bus.read_args(coe + "object_dictionary_list", {"request": dict(addr, listType="length", maxElements=4096)})["response"]["indices"]
    check(r == [9, 0, 1, 0, 1], f"list lengths {r}")
    r = bus.read_args(coe + "object_description", {"request": dict(addr, objectIndex=0x8000, maxLength=512)})["response"]["data"]
    check(bytes(r[6:]) == b"Settings", f"object description {bytes(r)}")
    r = bus.read_args(coe + "entry_description", {"request": dict(addr, objectIndex=0x2000, subIndex=2, valueInfo=0, maxLength=512)})["response"]["data"]
    check(bytes(r) == bytes([0, 0x20, 2, 0, 3, 0, 16, 0, 0x3F, 0]) + b"Offset", f"entry description {bytes(r)}")
    sdo = lambda **k: dict(addr, objectIndex=0x2000, subIndex=2, flags="noFlags", **k)
    bus.write_json(coe + "sdo", {"request": sdo(data=[0x39, 0x30], maxLength=2)})
    r = bus.read_args(coe + "sdo", {"request": sdo(maxLength=1024)})["response"]["data"]
    check(r == [0x39, 0x30], f"SDO written and read back: {r}")
    r = bus.read_args(coe + "sdo", {"request": dict(sdo(maxLength=1024), subIndex=0, flags="completeAccess")})["response"]["data"]
    check(len(r) == 22 and r[6:8] == [0x39, 0x30], f"complete access: {bytes(r).hex(' ')}")
    for what, req in (("a missing subindex", dict(sdo(maxLength=1024), subIndex=99)), ("a missing object", dict(sdo(maxLength=1024), objectIndex=0x9999))):
        try:
            bus.read_args(coe + "sdo", {"request": req})
            check(False, f"{what} is refused")
        except BusError as e:
            check(True, f"{what} is refused: {e}")
    try:
        bus.write_json(coe + "sdo", {"request": dict(sdo(data=[0] * 4, maxLength=4), objectIndex=0x1000, subIndex=0)})
        check(False, "a read-only object can't be written")
    except BusError as e:
        check(True, f"a read-only object can't be written: {e}")
    check(entry(json.loads(core.get_device_data(name, "coe")[1]), 0x2000, 2)["value"] == -2, "the parameter file keeps its own value")


def open_user(system, address):
    """A memory user (as MOTION or the PLC would open the area): returns (lib, user handle)."""
    import ctrlxdatalayer.clib
    lib = ctrlxdatalayer.clib.libcomm_datalayer
    vp = ctypes.c_void_p
    lib.DLR_factoryOpenMemory.argtypes = [vp, ctypes.POINTER(vp), ctypes.c_char_p]
    lib.DLR_factoryOpenMemory.restype = ctypes.c_int32
    lib.DLR_userBeginAccess.argtypes = [vp, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)), ctypes.c_uint32]
    lib.DLR_userBeginAccess.restype = ctypes.c_int32
    lib.DLR_userEndAccess.argtypes = [vp]
    lib.DLR_userEndAccess.restype = ctypes.c_int32
    lib.DLR_factoryCloseMemory.argtypes = [vp, vp]
    user = vp()
    r = lib.DLR_factoryOpenMemory(system.factory().get_handle(), ctypes.byref(user), address.encode())
    return lib, user, r


def user_access(lib, user, revision, size, write: bytes = None):
    p = ctypes.POINTER(ctypes.c_uint8)()
    r = lib.DLR_userBeginAccess(user, ctypes.byref(p), revision)
    if r != 0:
        return r, None
    try:
        if write is not None:
            ctypes.memmove(p, write, len(write))
            return 0, None
        return 0, ctypes.string_at(p, size)
    finally:
        lib.DLR_userEndAccess(user)


def check_flatbuffers():
    """Maps and node metadata built from the ENIs (app/fbs.py) decode the same as the real master's, both buses."""
    import base64
    from comm.datalayer import MemoryMap, Metadata
    from app import fbs
    from app.eni import Bus
    from app.master import Master

    def s(x):
        return x.decode() if isinstance(x, bytes) else x

    def md(m):
        o = m.Operations()
        return (m.NodeClass(), o.Read(), o.Write(), o.Create(), o.Delete(), o.Browse(), s(m.Description()),
                s(m.DescriptionUrl()), s(m.DisplayName()), m.DisplayFormat(), s(m.Unit()),
                [(s(m.References(i).Type()), s(m.References(i).TargetAddress())) for i in range(m.ReferencesLength())],
                [(s(m.Extensions(i).Key()), s(m.Extensions(i).Value())) for i in range(m.ExtensionsLength())])

    def mm(b):
        m = MemoryMap.MemoryMap.GetRootAs(b, 0)
        return [(s(v.Name()), v.Bitoffset(), v.Bitsize(), s(v.Type()), md(v.Metadata()))
                for v in (m.Variables(i) for i in range(m.VariablesLength()))]

    rec = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "recordings")
    for eni, dl in (("x3-22-1210/master-22-1210", "x3-22-1210/dl.jsonl"), ("x3-22-1211b/master-22-1211", "x3-22-1211b/dl.jsonl")):
        with open(os.path.join(rec, eni + ".xml"), "rb") as x, open(os.path.join(rec, eni + ".ini"), "rb") as i:
            m = Master(Bus.parse(x.read(), i.read()))
        nodes = m.data_nodes()
        same = maps = map_diff = 0
        bad = []
        with open(os.path.join(rec, dl)) as f:
            for line in f:
                d = json.loads(line)
                for area in ("input", "output"):
                    if d["path"] == RT + area + "/map" and d.get("fbs"):
                        equal = mm(fbs.memory_map(m.memory_map(area))) == mm(base64.b64decode(d["fbs"]))
                        maps += equal
                        map_diff += not equal
                g = nodes.get(d["path"])
                if g and g.get("meta_json") and d.get("meta"):
                    a = md(Metadata.Metadata.GetRootAs(fbs.metadata(g["meta_json"]), 0))
                    b = md(Metadata.Metadata.GetRootAs(base64.b64decode(d["meta"]), 0))
                    same += a == b
                    if a != b:
                        bad.append(d["path"])
        check(not bad and same > 20, f"{eni}: node metadata from the ENI = recorded for {same} nodes {bad[:2]}")
        check(maps >= 2 and not map_diff, f"{eni}: memory maps from the ENI = recorded ({maps} same, {map_diff} different)")


def check_machine(core, system, bus):
    """The machine side with I/O on the bus, as a PLC would use it: two more areas, opened as a memory user; a signal
    all the way there and back, and how long that takes."""
    from app import shm
    from app.machine import ADDRESS, BASE
    folder = os.path.join(os.path.dirname(DATA), "..", "..", "recordings", "x3-22-1209")
    with open(os.path.join(folder, "master-22.xml"), "rb") as x, open(os.path.join(folder, "master-22.ini"), "rb") as i:
        eni = x.read()                       # one channel made a 2 bit field, as the analog input modules have them
        old = b"<Name>XI190202/Channel_1_Sample_0.Value_0</Name><DataType>BYTE</DataType><BitSize>8</BitSize>"
        squeezed = re.sub(rb">\s+<", b"><", eni)
        check(squeezed.count(old) == 1, "test ENI: the channel to change is there")
        core.put_eni(squeezed.replace(old, old.replace(b"BYTE", b"BIT2").replace(b"8</BitSize>", b"2</BitSize>")), i.read())
    time.sleep(1.0)
    st = core.dl.status
    check(not st["rejected"] and all("not created" not in v for v in st["areas"].values()), f"I/O bus: areas {st['areas']}, refused nodes {st['rejected'][:3]}")
    a = core.sim.areas
    for k in ("from_devices", "to_devices"):
        info, m = bus.read(ADDRESS[k] + "/info"), bus.read(ADDRESS[k] + "/map")
        check(info.get("sizeBytes") == a[k]["size"] and info.get("type") == ("Input" if k == "from_devices" else "Output")
              and len(m.get("variables", [])) == len(a[k]["vars"]), f"{k}: {info.get('type')}, {info.get('sizeBytes')} bytes, {len(m.get('variables', []))} variables")
    users = {}
    for k, path in (("from", ADDRESS["from_devices"]), ("to", ADDRESS["to_devices"]), ("in", RT + "input"), ("out", RT + "output")):
        lib, users[k], r = open_user(system, path)
        check(r == 0, f"open {path} as a user ({r})")
    time.sleep(0.2)
    areas = {"from": a["from_devices"], "to": a["to_devices"], "in": a["input"], "out": a["output"]}

    def put(k, name, value):
        img = bytearray(areas[k]["size"])
        shm.put(img, areas[k]["vars"][name], value)
        return user_access(lib, users[k], areas[k]["revision"], areas[k]["size"], bytes(img))[0]

    def get(k, name):
        r, data = user_access(lib, users[k], areas[k]["revision"], areas[k]["size"])
        return shm.get(data, areas[k]["vars"][name]) if r == 0 else f"error {r}"

    def until(k, name, value, seconds=1.0):
        t = time.monotonic()
        while time.monotonic() - t < seconds:
            if get(k, name) == value:
                return (time.monotonic() - t) * 1000
            time.sleep(0.0002)
        return None
    # output: the machine program writes the bus, the simulation program sees the terminal; input: the other way
    delays = {"output": [], "input": []}
    for n in range(40):
        on = n % 2 == 0
        put("out", "XI112108/Out_Channel_5.Value", on)
        delays["output"].append(until("from", "XI112108/Out_Channel_5.Value", on))
        put("to", "XI112108/In_Channel_6.Value", on)
        delays["input"].append(until("in", "XI112108/In_Channel_6.Value", on))
        time.sleep(0.0013 * (n % 4))
    for k, d in delays.items():
        ok = None not in d
        check(ok, f"I/O {k} through the simulator, 40 changes: " + (f"mean {sum(d) / len(d):.1f} ms, longest {max(d):.1f} ms (4 ms cycle)" if ok else str(d)))
    # the same signals as Data Layer nodes
    drive = "ctrlX_DRIVE_XCS2_F_H_SoE_"
    to = ADDRESS["to_devices"] + "/data/"
    for name, values in (("XI112108/In_Channel_1.Value", (True, False, True, False)), ("XI190202/Channel_2_Sample_0.Value_0", (200, 0, 255)),
                         ("XI190202/Channel_1_Sample_0.Value_0", (3, 1, 0, 2)), (drive + "/Torque", (12.5, -3.0, 0.0, 7.0)),
                         ("XI522001/State.Receive_data_length", (30, 0)), ("XI522001/Receive_data.Value", (list(range(30)), [0] * 30))):
        got = []
        for v in values:
            bus.write(to + name, v)
            got.append(bus.read(to + name))
        check(got == list(values), f"written and read back as a node: {name} {str(got)[:60]}")
    try:
        with Variant() as v:
            v.set_string("abc")
            r, _ = bus.client.write_sync(to + "XI190202/Channel_2_Sample_0.Value_0", v)
        check(r == Result.INVALID_VALUE, f"a text for a number is refused: {r.name}")
    except AttributeError as e:
        check(False, str(e))
    node = ADDRESS["to_devices"] + "/data/XI112108/In_Channel_2.Value"
    bus.write(node, True)
    time.sleep(0.05)
    check(bus.read(RT + "input/data/XI112108/In_Channel_2.Value") is True, "an input set through its Data Layer node")
    check(get("in", "XI112108/In_Channel_2.Value") is True, "... reaches the bus and stays")
    bus.write(node, False)
    time.sleep(0.05)
    check(bus.read(RT + "input/data/XI112108/In_Channel_2.Value") is False, "... and goes off again through the node")
    v = bus.read(ADDRESS["from_devices"] + f"/data/{drive}/Position")
    check(isinstance(v, float), f"the drive's position as a node: {v}")
    row = next(x for x in bus.read(ADDRESS["from_devices"] + "/map")["variables"] if x["name"] == drive + "/Position")
    check((row.get("metadata") or {}).get("unit") == "mm", f"its row in the memory map: {row}")
    v = bus.read(ADDRESS["from_devices"] + "/data/XI522001/Transmit_data.Value")
    check(isinstance(v, list) and len(v) == 30, f"an array terminal as a node: {v}")
    check({"input", "output"} <= set(bus.browse(BASE.rstrip("/"))), f"browse {BASE}")
    check(len(bus.read(ADDRESS["from_devices"] + "/data")) == a["from_devices"]["size"], "the data node gives all bytes")
    for u in users.values():
        lib.DLR_factoryCloseMemory(system.factory().get_handle(), u)


def main():
    check_flatbuffers()
    system = ctrlxdatalayer.system.System("")
    system.start(True)                         # with a broker: this is the local Data Layer
    provider = system.factory().create_provider("ipc://")
    check(provider.start() == Result.OK, "provider started with a local broker")
    bus = DatalayerBus(system, "ipc://")
    tmp = tempfile.TemporaryDirectory()
    core = Core(os.path.join(tmp.name, "activeConfiguration", app.NAME), bus, DATA, os.path.join(tmp.name, "logs"), log=print)
    registry = NodeRegistry(provider, app.NAME, log=print)
    register(registry, core)
    core.serve(system, provider)
    time.sleep(1.0)
    st = core.dl.status
    try:
        check(st["nodes"] == len(core.sim.served_paths()) and not st["rejected"], f"nodes served: {st['nodes']}, refused: {st['rejected'][:5]}")
        own = [t for t in core.sim.rec.types if not t.startswith("types/datalayer/")]
        check(st["types"] == len(own), f"types registered: {st['types']} of {len(own)} (types/datalayer/* are the broker's)")
        check(all("not created" not in v for v in st["areas"].values()) and len(st["areas"]) == 4, f"areas: {st['areas']}")
        check(st["catch_all"] == "registered", f"catch-all: {st['catch_all']}")

        kids = bus.browse(MASTER.rstrip("/"))
        check({"admin", "device_access", "realtime_data"} <= set(kids), f"browse master instance -> {kids}")
        m = bus.metadata(MASTER + "admin/fieldbus_status/master_state")
        check(m["references"].get("readType") == "types/ethercat/master/master_state", f"metadata master_state -> {m['references']}")
        v = bus.read(MASTER + "admin/fieldbus_status/master_state")
        check(isinstance(v, dict), f"read master_state (flatbuffers -> JSON) -> {v}")

        r = bus.read_args(MASTER + "device_access/soe/parameter", {"request": {
            "addressType": "autoincrement", "address": 0, "driveNumber": 0, "elementFlags": "value", "idn": 76,
            "maxLength": 1024}})
        check(r.get("response", {}).get("data") == [0x41, 0], f"read S-0-0076 with arguments -> {r}")
        bus.write_json(MASTER + "device_access/soe/parameter", {"request": {
            "addressType": "autoincrement", "address": 0, "driveNumber": 0, "elementFlags": "value", "idn": 76,
            "maxLength": 1024, "data": [0x42, 0]}})
        r = bus.read_args(MASTER + "device_access/soe/parameter", {"request": {
            "addressType": "autoincrement", "address": 0, "driveNumber": 0, "elementFlags": "value", "idn": 76,
            "maxLength": 1024}})
        check(r.get("response", {}).get("data") == [0x42, 0], f"S-0-0076 after writing it -> {r}")
        info = bus.read_args(MASTER + "device_access/slave_online_info", {"request": {
            "addressType": "autoincrement", "address": 0}})
        check(info.get("response", {}).get("ethercatAddr") == 1001, "slave_online_info of position 0 -> 1001")
        st1 = bus.read_args(MASTER + "device_access/slave_status", {"request": {"addressType": "fixedphysical", "address": 1001}})
        check(st1 == {"response": {"status": 0}}, f"slave_status of 1001 as MOTION asks -> {st1}")
        ci = bus.read_args(MASTER + "device_access/slave_config_info", {"request": {"addressType": "fixedphysical", "address": 1001}})
        check(ci.get("response", {}).get("slaveName") == "ctrlX_DRIVE_XCS2_F_H_SoE_", "slave_config_info of 1001 -> XCS2")
        try:
            bus.read_args(MASTER + "device_access/soe/parameter", {"request": {
                "addressType": "autoincrement", "address": 0xFFFF, "driveNumber": 0, "elementFlags": "value",
                "idn": 76, "maxLength": 1024}})
            check(False, "SoE read of a device without SoE fails")
        except BusError as e:
            check(True, f"SoE read of a position without recorded parameters fails ({e.code})")

        try:
            bus.read(MASTER + "not/recorded/path")
            check(False, "an unrecorded path is refused")
        except BusError as e:
            check(e.code == "DL_INVALID_ADDRESS", f"an unrecorded path is refused ({e.code})")
        check(any(e["path"] == MASTER + "not/recorded/path" for e in core.sim.log_since(0, 100000)),
              "the unrecorded path is in the access log")

        cur = bus.read(RT + "input/data/Master/States.Current")
        check(cur == 8, f"read process data node Master/States.Current -> {cur}")
        rinfo = bus.read(RT + "input/info")
        check(rinfo.get("sizeBytes") == core.sim.areas["input"]["size"], f"input area info (from the library) -> {rinfo}")
        rmap = bus.read(RT + "output/map")
        n_out = len(core.sim.areas["output"]["vars"])
        check(len(rmap.get("variables", [])) == n_out, f"output map has {len(rmap.get('variables', []))} variables ({n_out} recorded)")

        # the realtime areas as MOTION would use them
        a_in, a_out = core.sim.areas["input"], core.sim.areas["output"]
        lib, user, r = open_user(system, RT + "input")
        check(r == 0, f"open input area as a user ({r})")
        time.sleep(0.1)
        r, data = user_access(lib, user, a_in["revision"], a_in["size"])
        sw_vars = [v for n, v in a_in["vars"].items() if n.endswith("AT.Servodrive_profile_Status_word")]
        from app import shm

        def still(image):                           # without the status words' bit 0, which toggles every cycle
            b = bytearray(image)
            for v in sw_vars:
                shm.put(b, v, shm.get(b, v) & ~1)
            return bytes(b)
        check(r == 0 and still(data) == still(core.sim.image("input")), f"user reads the input image ({r})")
        bits = set()
        for _ in range(60):
            bits.add(shm.get(user_access(lib, user, a_in["revision"], a_in["size"])[1], sw_vars[0]) & 1)
            time.sleep(0.003)
        check(bits == {0, 1}, f"user sees status word bit 0 toggle ({sorted(bits)})")
        core.sim.write(RT + "input/data/Master/States.Current", 4)
        time.sleep(0.1)
        r, data = user_access(lib, user, a_in["revision"], a_in["size"])
        v = a_in["vars"]["Master/States.Current"]
        check(r == 0 and data[v["bitoffset"] // 8] == 4, "a changed input variable reaches the area")
        lib.DLR_factoryCloseMemory(system.factory().get_handle(), user)

        lib, user, r = open_user(system, RT + "output")
        check(r == 0, f"open output area as a user ({r})")
        time.sleep(0.1)
        new = bytearray(core.sim.image("output"))
        first = sorted(a_out["vars"].values(), key=lambda x: x["bitoffset"])[0]
        new[first["bitoffset"] // 8] ^= 0xFF
        r, _ = user_access(lib, user, a_out["revision"], a_out["size"], bytes(new))
        check(r == 0, f"user writes the output area ({r})")
        time.sleep(0.2)
        check(core.sim.image("output") == bytes(new), "the output change reaches the simulator's image")
        rt = [e for e in core.sim.log_since(0, 100000) if e["op"] == "rt-output"]
        check(bool(rt) and first["name"] in rt[-1]["args"], f"output change logged: {rt[-1]['args'] if rt else None}")
        # the drive module answers through the areas as MOTION drives it: enable + position command
        mods = core.sim.devices.state() if core.sim.devices else {}
        dev0 = (mods.get("devices") or [{}])[0]
        check(dev0.get("status") == "running", f"XCS2 simulated by module {dev0.get('module')!r}: {dev0.get('status')} "
                                               f"{dev0.get('error', '')} ({mods.get('host')})")
        name = "ctrlX_DRIVE_XCS2_F_H_SoE_/"
        cw, cmd = a_out["vars"][name + "MDT.Servodrive_profile_Control_word"], a_out["vars"][name + "MDT.Cyclic_Position_control_Command_value"]
        out = bytearray(core.sim.image("output"))
        out[cw["bitoffset"] // 8:cw["bitoffset"] // 8 + 2] = (0xE000).to_bytes(2, "little")
        out[cmd["bitoffset"] // 8:cmd["bitoffset"] // 8 + 4] = (123456).to_bytes(4, "little", signed=True)
        r, _ = user_access(lib, user, a_out["revision"], a_out["size"], bytes(out))
        time.sleep(0.2)
        lib.DLR_factoryCloseMemory(system.factory().get_handle(), user)
        lib, user, r = open_user(system, RT + "input")
        time.sleep(0.1)
        r, data = user_access(lib, user, a_in["revision"], a_in["size"])
        sw, act = a_in["vars"][name + "AT.Servodrive_profile_Status_word"], a_in["vars"][name + "AT.Position_Controller_Position_actual_value"]
        swv = int.from_bytes(data[sw["bitoffset"] // 8:sw["bitoffset"] // 8 + 2], "little")
        actv = int.from_bytes(data[act["bitoffset"] // 8:act["bitoffset"] // 8 + 4], "little", signed=True)
        check(swv & 0xC008 == 0xC008 and actv == 123456,
              f"module: status word {swv:#06x} (AF, following), actual position {actv} through the areas")
        lib.DLR_factoryCloseMemory(system.factory().get_handle(), user)
        r = bus.read_args(MASTER + "device_access/soe/parameter", {"request": {"addressType": "autoincrement", "address": 0,
                     "driveNumber": 0, "elementFlags": "value", "idn": 0x8000 | 2251, "maxLength": 1024}})
        last = [e for e in core.sim.log_since(0, 100000) if e["op"] == "read" and "soe" in e["path"]][-1]
        check("(module)" in last.get("answer", ""), f"SoE read answered by the module: {last.get('answer', '')[:60]}")
        # the same drive over S/IP, on its own address (DRIVE Connect's way): live values while the cycle runs
        from tests.test_sip import Client, s
        net = core.sim.devices.runs[0].info()["net"]
        check(net and net[0]["status"] == "listening", f"S/IP port: {net}")
        sip = Client((net[0]["address"], net[0]["port"]))
        kind, _, messages = sip.connect()
        check(kind == 64 and 71 in messages, f"S/IP connect, messages {messages}")
        act51 = int.from_bytes(sip.data(s(51))[1], "little", signed=True)
        sw135 = int.from_bytes(sip.data(s(135))[1], "little")
        check(act51 == 123456 and sw135 & 0xC008 == 0xC008, f"S/IP: S-0-0051 {act51}, S-0-0135 {sw135:#06x} (live)")
        check(sip.everything(s(1))["unit"] == "µs", "S/IP: unit as UTF-8")
        sip.close()
        check(st["cycles"] > 50 and not st["rt_error"], f"realtime cycles {st['cycles']}, error: {st['rt_error']!r}")

        # an ENI download as I/O Engineering / io-config do it, through the Data Layer
        from app.master import checksum
        state = MASTER + "admin/fieldbus_status/master_state"
        with open(os.path.join(os.path.dirname(DATA), "..", "..", "recordings", "x3-22-1210", "master-22-1210.xml"), "rb") as f:
            eni = f.read()
        # one device by itself, then the master: the devices follow
        slave, addr = MASTER + "device_access/slave_state", {"addressType": "fixedphysical", "address": 1001}
        bus.write_json(slave, {"request": dict(addr, newState="preop")})
        r = bus.read_args(slave, {"request": addr}).get("response", {})
        check(r.get("currentState") == "preop", f"slave_state -> preop: {r}")
        al = bus.read_args(MASTER + "device_access/slave_online_info", {"request": addr})["response"]["alStatus"]
        check(al == 2, f"alStatus follows: {al}")
        bus.write(state, {"request": {"newState": "safeop"}})
        try:
            bus.write_json(slave, {"request": dict(addr, newState="op")})
            check(False, "a device above the master's state is refused")
        except BusError as e:
            check(True, f"a device above the master's state is refused: {e}")
        bus.write(state, {"request": {"newState": "init"}})
        try:
            bus.read_args(MASTER + "device_access/soe/parameter", {"request": dict(addr, driveNumber=0, elementFlags="value", idn=76, maxLength=1024)})
            check(False, "SoE in Init is refused")
        except BusError as e:
            check(True, f"SoE in Init is refused: {e}")
        check(bus.read(state).get("response", {}).get("currentState") == "init", "master_state -> init")
        bus.write(MASTER + "admin/fieldbus_config", {"request": {"eni": list(eni), "ini": list(b"[EtherCAT.Master]\r\nCycleTimeUs=4000\r\n")}})
        sums = bus.read(MASTER + "admin/fieldbus_config/checksum").get("response", {}).get("checksums", [])
        check(sums and sums[0]["checksum"] == checksum(eni), "fieldbus_config written, checksum of the new ENI")
        old = core.sim
        bus.write(state, {"request": {"newState": "op"}})
        for _ in range(60):
            if core.sim is not old and core.dl is not None:
                break
            time.sleep(0.1)
        time.sleep(1.0)
        check(len(core.sim.master.bus.devices) == 3 and core.dl.status["areas"].get("input", "").startswith("240 bytes"),
              f"bus rebuilt from the download: {len(core.sim.master.bus.devices)} devices, areas {core.dl.status['areas']}")
        check(bus.read(state).get("response", {}).get("currentState") == "op", "master back in op")
        check_machine(core, system, bus)
        check_coe(core, bus)
        st = core.dl.status
        rep = core.report()
        check(rep["accesses"] and "motion/state/opstate" in rep["motion_snapshot"] and os.path.exists(rep["saved_as"]),
              f"report made with {len(rep['accesses'])} accesses, snapshot {list(rep['motion_snapshot'])[:3]}")
        ops = {e["op"] for e in core.sim.log_since(0, 100000)}
        check({"read", "write", "metadata", "browse"} <= ops, f"logged operations: {sorted(ops)}")
        with open(core.log_path) as f:
            check(sum(1 for _ in f) == core.sim.count, "the log file has every access")
    finally:
        registry.clear()
        core.stop()
        bus.close()
        provider.stop()
        provider.close()
        system.stop(True)
        tmp.cleanup()
    print("FAILED: " + "; ".join(failures) if failures else "ALL OK", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
