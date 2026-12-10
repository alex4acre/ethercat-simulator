"""Read-only recording of the EtherCAT master through the Data Layer client (exact bytes).
Run in smtest: python3 dl_record.py <paths.json> <out.jsonl>
paths.json: {"nodes": [...], "types": [...], "areas": [...]}"""
import base64, json, sys, ctrlxdatalayer
from ctrlxdatalayer.variant import Result, VariantType

paths = json.load(open(sys.argv[1]))
out = open(sys.argv[2], "w")
s = ctrlxdatalayer.system.System("")
s.start(False)
c = s.factory().create_client("tcp://boschrexroth:boschrexroth@192.168.7.22?sslport=443")
conv = s.json_converter()
assert c.is_connected()
SIMPLE = {VariantType.BOOL8: "bool8", VariantType.INT8: "int8", VariantType.UINT8: "uint8",
          VariantType.INT16: "int16", VariantType.UINT16: "uint16", VariantType.INT32: "int32",
          VariantType.UINT32: "uint32", VariantType.INT64: "int64", VariantType.UINT64: "uint64",
          VariantType.FLOAT32: "float32", VariantType.FLOAT64: "float64", VariantType.STRING: "string"}


def variant(v):
    t = v.get_type()
    d = {"vtype": t.name}
    if t == VariantType.FLATBUFFERS:
        d["fbs"] = base64.b64encode(bytes(v.get_flatbuffers())).decode()
    else:
        r, j = conv.converter_generate_json_simple(v, -1)
        with j:
            d["json"] = json.loads(j.get_string()) if r == Result.OK else None
    return d


def rec(**kw):
    out.write(json.dumps(kw) + "\n")


for p in paths["types"]:
    r, v = c.read_sync(p)
    with v:
        rec(kind="type", path=p, result=r.name, **(variant(v) if r == Result.OK else {}))

for p in paths["nodes"] + [a + "/" + x for a in paths["areas"] for x in ("info", "map", "maps-custom")] + paths["areas"]:
    e = {"kind": "node", "path": p}
    r, v = c.metadata_sync(p)
    with v:
        e["meta_result"] = r.name
        if r == Result.OK:
            e["meta"] = base64.b64encode(bytes(v.get_flatbuffers())).decode()
    r, v = c.browse_sync(p)
    with v:
        e["browse"] = list(v.get_array_string() or []) if r == Result.OK else None
    r, v = c.read_sync(p)
    with v:
        e["read_result"] = r.name
        if r == Result.OK:
            e.update(variant(v))
    rec(**e)

c.close()
s.stop(False)
print("done")
