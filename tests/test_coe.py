# SPDX-License-Identifier: MIT

"""CoE: ESI -> parameter file (app/coe.py), and the object dictionary of a module (modules/sdk/coe.rs, in generic-io)
answering the master's CoE nodes."""

import json
import os
import tempfile
import unittest

from app import coe, wasmhost
from app.core import Core
from app.sim import MASTER, Sim
from tests.test_app import DATA, REC, ROOT
from tests.test_machine import STATE, io_bus

XI = {"vendorId": 36, "productCode": 0x242A2C, "revisionNumber": 0x100, "serialNumber": 0}     # XI522001 on the test bus
COE = MASTER + "device_access/coe/"
REAL = os.path.join(ROOT, "..", "io-config", "tests", "data")        # recorded on a ctrlX CORE X3, with the ESIs

SUB = "<SubItem><SubIdx>{}</SubIdx><Name>{}</Name><Type>{}</Type><BitSize>{}</BitSize><BitOffs>{}</BitOffs><Flags>{}</Flags></SubItem>"
RO, RW, PRE = "<Access>ro</Access>", "<Access>rw</Access>", '<Access WriteRestrictions="PreOP">rw</Access><Setting>1</Setting>'
INFO = "<SubItem><Name>{}</Name><Info><DefaultData>{}</DefaultData></Info></SubItem>"


def obj(index, name, typ, bits, info="", flags=""):
    return f"<Object><Index>#x{index:04X}</Index><Name LcId='1031'>(de)</Name><Name LcId='1033'>{name}</Name><Type>{typ}</Type><BitSize>{bits}</BitSize>" \
           f"<Info>{info}</Info>{'<Flags>' + flags + '</Flags>' if flags else ''}</Object>"


def esi(product=0x242A2C, revision=0x100, vendor=36) -> bytes:
    """A small ESI with one device: the kinds of objects ctrlX I/O has."""
    types = "".join([
        "<DataType><Name>DT1018</Name><BitSize>144</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, RO),
        "".join(SUB.format(i + 1, n, "UDINT", 32, 16 + 32 * i, RO) for i, n in enumerate(("Vendor ID", "Product code", "Revision", "Serial number"))), "</DataType>",
        "<DataType><Name>DT1C12ARR</Name><BaseType>UINT</BaseType><BitSize>32</BitSize><ArrayInfo><LBound>1</LBound><Elements>2</Elements></ArrayInfo></DataType>",
        "<DataType><Name>DT1C12</Name><BitSize>48</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, PRE.replace("<Setting>1</Setting>", "")),
        "<SubItem><Name>Elements</Name><Type>DT1C12ARR</Type><BitSize>32</BitSize><BitOffs>16</BitOffs><Flags><Access WriteRestrictions='PreOP'>rw</Access></Flags></SubItem></DataType>",
        "<DataType><Name>DT0810EN05</Name><BaseType>USINT</BaseType><BitSize>5</BitSize><EnumInfo><Text>9600 Baud</Text><Enum>7</Enum></EnumInfo></DataType>",
        "<DataType><Name>DT8000</Name><BitSize>32</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, RO), SUB.format(1, "Baud rate", "DT0810EN05", 5, 16, PRE),
        SUB.format(3, "Termination", "BOOL", 1, 24, PRE), "</DataType>",
        "<DataType><Name>DT2000</Name><BitSize>176</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, RO), SUB.format(1, "Gain", "REAL", 32, 16, RW),
        SUB.format(2, "Offset", "INT", 16, 48, RW), SUB.format(3, "Label", "STRING(10)", 80, 64, RW), SUB.format(4, "Command", "UDINT", 32, 144, "<Access>wo</Access>"), "</DataType>",
        "<DataType><Name>DT7000</Name><BitSize>256</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, RO), SUB.format(1, "Value", "ARRAY [0..29] OF BYTE", 240, 16, RW), "</DataType>",
        "<DataType><Name>DTF100</Name><BitSize>32</BitSize>", SUB.format(0, "SubIndex 000", "USINT", 8, 0, RO), SUB.format(1, "Periphery voltage ok", "BOOL", 1, 16, RO),
        SUB.format(2, "Error", "BOOL", 1, 17, RO), "</DataType>"])
    objects = "".join([
        obj(0x1000, "Device type", "UDINT", 32, "<DefaultData>89130000</DefaultData>", RO),
        obj(0x1008, "Device name", "STRING(8)", 64, "<DefaultString>XI522001</DefaultString>", RO),
        obj(0x1018, "Identity", "DT1018", 144, INFO.format("SubIndex 000", "04") + INFO.format("Vendor ID", "24000000")),
        obj(0x10F8, "Timestamp", "ULINT", 64, "", "<Access>rw</Access><PdoMapping>t</PdoMapping>"),
        obj(0x1C12, "Sync manager 2 assignment", "DT1C12", 48, INFO.format("SubIndex 000", "02") + INFO.format("SubIndex 001", "0016") + INFO.format("SubIndex 002", "0116")),
        obj(0x2000, "Values", "DT2000", 176, "".join(INFO.format(n, v) for n, v in (("SubIndex 000", "04"), ("Gain", "0000C03F"), ("Offset", "FEFF"), ("Label", "6162"), ("Command", "00000000")))),
        obj(0x7000, "Transmit data", "DT7000", 256, INFO.format("SubIndex 000", "01")),
        obj(0x8000, "Settings", "DT8000", 32, INFO.format("SubIndex 000", "03") + INFO.format("Baud rate", "0E")),
        obj(0xF100, "Device state", "DTF100", 32, INFO.format("SubIndex 000", "02"))])
    return (f"<?xml version='1.0'?><EtherCATInfo><Vendor><Id>{vendor}</Id></Vendor><Descriptions><Devices><Device>"
            f"<Type ProductCode='#x{product:08X}' RevisionNo='#x{revision:08X}'>XI522001</Type><Name>RS485</Name><Profile><Dictionary><DataTypes>{types}</DataTypes>"
            f"<Objects>{objects}</Objects></Dictionary></Profile></Device></Devices></Descriptions></EtherCATInfo>").encode()


def entry(d, index, sub):
    return next(e for o in d["objects"] if o["index"] == f"0x{index:04X}" for e in o["entries"] if e["sub"] == sub)


class ParameterFileTest(unittest.TestCase):

    def test_from_esi(self):
        d = coe.from_esi(esi(), XI, "xi.xml")
        self.assertEqual((d["device"]["type"], d["source"], len(d["objects"])), ("XI522001", "xi.xml", 9))
        self.assertEqual([entry(d, 0x2000, s)["value"] for s in range(5)], [4, 1.5, -2, "ab", 0])
        self.assertEqual(entry(d, 0x1008, 0)["value"], "XI522001")
        e = entry(d, 0x8000, 1)
        self.assertEqual((e["value"], e["bits"], e["type"], e["type_index"], e["write_in"], e["choices"]), (14, 5, "USINT", "0x0810", ["preop"], {"7": "9600 Baud"}))
        self.assertEqual((entry(d, 0x8000, 2)["type"], entry(d, 0x8000, 2)["bits"]), ("PADDING", 3))
        self.assertEqual(entry(d, 0x1018, 2)["value"], 0x242A2C)                     # from the bus
        self.assertEqual(d["objects"][0]["name"], "Device type")                     # the English name
        self.assertEqual([entry(d, 0x1C12, s)["value"] for s in range(3)], [2, 0x1600, 0x1601])

    def test_wrong_files(self):
        for data, text in ((esi(product=5), "product code 0x242A2C"), (esi(vendor=2), "vendor 0x2"), (b"<a/>", "not an ESI"), (b"hello", "not valid XML"),
                           (b"<!DOCTYPE x><EtherCATInfo/>", "DOCTYPE"), (esi().replace(b"<Object>", b"<X>").replace(b"</Object>", b"</X>"), "no object dictionary")):
            with self.assertRaisesRegex(coe.CoeError, text):
                coe.from_esi(data, XI)
        self.assertIn("revision 0x90", coe.from_esi(esi(revision=0x90), XI)["note"])

    def test_round_trip_and_edits(self):
        d = coe.from_esi(esi(), XI, "xi.xml")
        self.assertEqual(coe.load(coe.dump(d), XI), d)

        def edited(index, at, **changes):
            x = json.loads(coe.dump(d))
            entry(x, index, at).update(changes)
            return json.dumps(x).encode()
        self.assertEqual(entry(coe.load(edited(0x2000, 2, value="0x10"), XI), 0x2000, 2)["value"], "0x10")
        for changes, text in (((0x2000, 2, {"value": 40000}), "0x2000:2 Offset: 40000: outside -32768 to 32767"), ((0x8000, 1, {"value": 32}), "outside 0 to 31"),
                              ((0x2000, 3, {"value": "x" * 11}), "longer than 10"), ((0x2000, 1, {"value": "a"}), "a number is expected"),
                              ((0x2000, 2, {"value": 1.5}), "whole number"), ((0x2000, 2, {"type": "FOO"}), "not known"), ((0x2000, 2, {"bits": 99}), "do not fit"),
                              ((0x2000, 2, {"sub": 1}), "must go up"), ((0x2000, 2, {"access": "x"}), "access")):
            with self.assertRaisesRegex(coe.CoeError, text):
                coe.load(edited(changes[0], changes[1], **changes[2]), XI)
        for data in (b"", b"[]", b"{}", b'{"format": "ecat-sim-coe/1", "objects": [5]}', b"\xff"):
            with self.assertRaises(coe.CoeError):
                coe.load(data, XI)
        with self.assertRaisesRegex(coe.CoeError, "is for XI522001"):
            coe.load(coe.dump(d), dict(XI, productCode=1))

    def test_startup(self):
        d = coe.from_esi(esi(), XI)
        coe.add_startup(d, [[["PS"], 0x1C12, 0, True, bytes.fromhex("01000516")], [["PS"], 0x8000, 1, False, b"\x07"], [["PS"], 0x9999, 1, False, b"\x07"]])
        self.assertEqual([entry(d, 0x1C12, s)["value"] for s in range(3)], [1, 0x1605, 0x1601])
        self.assertEqual((entry(d, 0x8000, 1)["value"], entry(d, 0x8000, 1)["startup"]), (7, True))

    def test_values(self):
        for typ, bits, value, data in (("DINT", 32, -2, "feffffff"), ("ULINT", 64, 2 ** 64 - 1, "ff" * 8), ("REAL", 32, 0.1, "cdcccc3d"), ("BOOL", 1, 1, "01"),
                                       ("OCTET_STRING", 16, "01 A2", "01a2"), ("SINT", 8, -128, "80"), ("LREAL", 64, 0.1, "9a9999999999b93f")):
            self.assertEqual(coe.encode(value, typ, bits).hex(), data)
            self.assertEqual(coe.decode(bytes.fromhex(data), typ, bits), value)


@unittest.skipUnless(os.path.exists(os.path.join(REAL, "x3-coe.json")), "the recordings of real devices are not here")
class RealDevicesTest(unittest.TestCase):
    """The dictionaries made from the ESIs against what the same devices answered on the X3 (their SDO information)."""

    def test_against_the_recording(self):
        with open(os.path.join(REAL, "x3-coe.json"), encoding="utf-8") as f:
            rec = json.load(f)
        raw = lambda r: bytes((r or {}).get("response", {}).get("data", []))
        word = lambda b, i: b[i] | b[i + 1] << 8
        total = same = 0
        for pos, name in (("0", "XB-EC-12"), ("65534", "XI422202"), ("65533", "XI522001")):
            with open(os.path.join(REAL, "esi", f"BoschRexroth_ctrlX_IO_{name}.xml"), "rb") as f:
                data = f.read()
            real = rec[pos]["objects"]
            ident = [int.from_bytes(bytes(real["4120"]["values"][s]["response"]["data"]), "little") for s in "123"]
            got = coe.compact(coe.from_esi(data, dict(zip(("vendorId", "productCode", "revisionNumber"), ident))))["objects"]
            self.assertEqual([o[0] for o in got], rec[pos]["list"]["all"]["response"]["indices"])
            for o in got:
                r = real[str(o[0])]
                if o[0] in (0x10F3, 0x1C32, 0x1C33):           # filled while running / entries the devices report beyond the ESI
                    continue
                self.assertEqual((o[2], o[4][-1][0]), (raw(r["desc"])[5], raw(r["desc"])[4]), hex(o[0]))
                for e in o[4]:
                    d = raw(r["entries"][str(e[0])])
                    total += 1
                    same += [e[1], e[2], e[3], e[4].lower()] == [word(d, 4), word(d, 6), word(d, 8), d[10:].decode("latin-1").lower()]
        self.assertGreater(total, 180)
        self.assertLessEqual(total - same, 7)                  # the lengths of version and name texts


@unittest.skipUnless(wasmhost.available(), "wasmtime not available")
class CoeModuleTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        folder = os.path.join(self.dir.name, "devices", "XI522001")
        os.makedirs(folder)
        bus = io_bus()
        self.pos = next(d.position for d in bus.devices if d.name == "XI522001")
        self.device = bus.devices[self.pos]
        with open(os.path.join(folder, "coe.json"), "wb") as f:
            f.write(coe.dump(coe.from_esi(esi(), self.device.identity, "xi.xml")))
        self.sim = Sim(REC, bus=bus, data_dir=self.dir.name, builtin_dir=os.path.join(ROOT, "app", "data"), app_log=lambda *a: None, cache_dir=self.dir.name)

    def tearDown(self):
        self.sim.close()
        self.dir.cleanup()

    def ask(self, node, pos=None, **r):
        a = self.sim.read(COE + node, {"request": {"addressType": "autoincrement", "address": -(self.pos if pos is None else pos) & 0xFFFF, **r}})
        return a.value["response"] if a.result == "OK" else a.note

    def sdo(self, index, sub, **r):
        a = self.ask("sdo", objectIndex=index, subIndex=sub, **{"flags": "noFlags", "maxLength": 1024, **r})
        return bytes(a["data"]).hex() if isinstance(a, dict) else a

    def put(self, index, sub, data, **r):
        a = self.sim.write(COE + "sdo", {"request": {"addressType": "autoincrement", "address": -self.pos & 0xFFFF, "objectIndex": index, "subIndex": sub,
                                                     "flags": "noFlags", "data": list(bytes.fromhex(data)), **r}})
        return a.result if a.result == "OK" else a.note

    def master(self, state):
        self.assertEqual(self.sim.write(STATE, {"request": {"newState": state}}).result, "OK")

    def test_information(self):
        self.assertEqual(self.ask("object_dictionary_list", listType="length")["indices"], [9, 0, 1, 0, 1])
        self.assertEqual(self.ask("object_dictionary_list", listType="all", maxElements=4096)["indices"], [0x1000, 0x1008, 0x1018, 0x10F8, 0x1C12, 0x2000, 0x7000, 0x8000, 0xF100])
        self.assertEqual(self.ask("object_dictionary_list", listType="all", maxElements=2)["indices"], [0x1000, 0x1008])
        self.assertEqual(self.ask("object_dictionary_list", listType="startupParam")["indices"], [0x8000])
        self.assertEqual(bytes(self.ask("object_description", objectIndex=0x8000)["data"]), bytes([0, 0x80, 0x2A, 0, 4, 9]) + b"Settings")
        self.assertEqual(bytes(self.ask("object_description", objectIndex=0x1C12)["data"])[2:6], bytes([6, 0, 2, 8]))
        self.assertEqual(bytes(self.ask("entry_description", objectIndex=0x8000, subIndex=1)["data"]), bytes([0, 0x80, 1, 0, 0x10, 8, 5, 0, 0x0F, 2]) + b"Baud rate")
        self.assertIn("Object does not exist", self.ask("object_description", objectIndex=0x9999))
        self.assertIn("Subindex does not exist", self.ask("entry_description", objectIndex=0x8000, subIndex=9))

    def test_read_and_write(self):
        self.assertEqual((self.sdo(0x1000, 0), self.sdo(0x1008, 0), self.sdo(0x2000, 1)), ("89130000", b"XI522001".hex(), "0000c03f"))
        self.assertEqual(self.put(0x2000, 2, "0500"), "OK")
        self.assertEqual(self.put(0x2000, 3, "7A"), "OK")                            # a shorter text
        self.assertEqual((self.sdo(0x2000, 2), self.sdo(0x2000, 3)), ("0500", "7a"))
        self.assertEqual(self.put(0x2000, 4, "01000000"), "OK")
        for got, text in ((self.sdo(0x2000, 4), "read a write only"), (self.put(0x1000, 0, "00000000"), "write a read only"), (self.put(0x2000, 2, "05"), "too short"),
                          (self.put(0x2000, 2, "050000"), "too long"), (self.sdo(0x8000, 2), "Unsupported access"), (self.sdo(0x1234, 0), "Object does not exist"),
                          (self.sdo(0x8000, 77), "Subindex does not exist"), (self.put(0x8000, 1, "07"), "device state")):
            self.assertIn(text, got)
        self.master("preop")
        self.assertIn("out of range", self.put(0x8000, 1, "FF"))
        self.assertEqual(self.put(0x8000, 1, "07"), "OK")
        self.master("op")
        self.assertEqual((self.sdo(0x8000, 1), self.sdo(0x2000, 2)), ("07", "0500"))     # kept over a state change

    def test_complete_access(self):
        self.master("preop")
        ca = {"flags": "completeAccess"}
        self.assertEqual(self.sdo(0x8000, 0, **ca), "03000e00")
        self.assertEqual(self.sdo(0x8000, 1, **ca), "0e00")
        self.assertEqual(self.put(0x8000, 1, "0701", **ca), "OK")
        self.assertEqual((self.sdo(0x8000, 1), self.sdo(0x8000, 3)), ("07", "01"))
        self.assertEqual(self.put(0x1C12, 0, "01000516", **ca), "OK")
        self.assertEqual(self.sdo(0x1C12, 0, **ca), "010005160116")
        self.assertIn("write a read only", self.put(0x8000, 0, "04000701", **ca))        # subindex 0 is 3
        self.assertIn("too long", self.put(0x1C12, 0, "0100051600000000", **ca))

    def test_process_data(self):
        """Objects in the process data show it: outputs as the master sends them, inputs as the device does."""
        from app import shm
        shm.put(self.sim.images["output"], self.sim.areas["output"]["vars"]["XI522001/Transmit_data.Value"], list(range(30)))
        self.sim.cycle()
        self.assertEqual(self.sdo(0x7000, 1), bytes(range(30)).hex())
        self.assertEqual(self.sdo(0xF100, 1), "01")                                  # periphery voltage ok
        self.sim.devices.runs[self.pos].inst.settings({"supply": False})
        self.sim.cycle()
        self.assertEqual(self.sdo(0xF100, 1), "00")

    def test_startup_writes(self):
        """The ENI writes 0x1C12 at PreOp -> SafeOp, each time."""
        want = next(b for t, i, s, c, b in coe.startup(self.device.coe_init) if i == 0x1C12 and len(b) > 1)
        self.master("preop")
        self.put(0x1C12, 1, "FFFF")
        self.assertEqual(self.sdo(0x1C12, 1), "ffff")
        self.master("op")
        self.assertEqual(self.sdo(0x1C12, 1), want[2:4].hex())

    def test_devices_without_dictionary(self):
        other = next(d.position for d in self.sim.master.bus.devices if d.name == "XI422202")
        self.assertIn("upload the device's ESI", self.ask("sdo", pos=other, objectIndex=0x1000, subIndex=0))
        self.assertIn("gives the device no CoE", self.ask("sdo", pos=0, objectIndex=0x1000, subIndex=0))
        self.sim.write(MASTER + "device_access/slave_state", {"request": {"addressedRequest": {"addressType": "autoincrement", "address": -self.pos & 0xFFFF}, "newState": "init"}})
        self.assertIn(f"position {self.pos}", self.sdo(0x1000, 0))                   # no mailbox in Init


@unittest.skipUnless(wasmhost.available(), "wasmtime not available")
class CoeUploadTest(unittest.TestCase):

    def test_upload_download_remove(self):
        with tempfile.TemporaryDirectory() as d:
            data_dir = os.path.join(d, "data")
            folder = os.path.join(ROOT, "recordings", "x3-22-1209")
            from tests.test_app import FakeBus
            core = Core(data_dir, FakeBus(), DATA, os.path.join(d, "logs"), log=lambda m: None)
            try:
                with open(os.path.join(folder, "master-22.xml"), "rb") as x, open(os.path.join(folder, "master-22.ini"), "rb") as i:
                    core.put_eni(x.read(), i.read())
                run = lambda: next(r for r in core.sim.devices.runs if r.device.name == "XI522001")
                self.assertEqual(run().info()["data"], {})
                with self.assertRaisesRegex(ValueError, "product code"):
                    core.put_device_data("XI422202", "coe", "xi.xml", esi())
                with self.assertRaisesRegex(ValueError, "is expected"):
                    core.put_device_data("XI522001", "coe", "xi.par", esi())
                info = core.put_device_data("XI522001", "coe", "xi.xml", esi())
                self.assertEqual((info["status"], info["data"], info["data_errors"]), ("running", {"coe": "coe.json"}, {}))
                self.assertEqual((info["data_info"]["coe"]["source"], info["data_info"]["coe"]["objects"]), ("xi.xml", 9))
                name, text = core.get_device_data("XI522001", "coe")
                self.assertEqual(name, "XI522001-coe.json")
                params = json.loads(text)
                self.assertTrue(entry(params, 0x1C12, 1).get("startup"))             # the ENI's startup write is in it
                entry(params, 0x2000, 2)["value"] = 1234
                core.put_device_data("XI522001", "coe", "edited.json", json.dumps(params).encode())
                self.assertEqual(core.device_state(run().device.position)["coe_objects"], 9)
                # a file that does not fit any more: the I/O runs without CoE
                path = os.path.join(data_dir, "devices", "XI522001", "coe.json")
                with open(path, "wb") as f:
                    f.write(text.replace(b"0x00242A2C", b"0x00242A2D"))
                core.restart("test")
                info = run().info()
                self.assertEqual(info["status"], "running")
                self.assertIn("is for XI522001", info["data_errors"]["coe"])
                core.delete_device_data("XI522001", "coe")
                self.assertEqual(run().info()["data"], {})
                with self.assertRaises(KeyError):
                    core.delete_device_data("XI522001", "coe")
            finally:
                core.stop()


if __name__ == "__main__":
    unittest.main()
