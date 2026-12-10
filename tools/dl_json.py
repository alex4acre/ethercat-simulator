"""Add "json_value" (the value as JSON) to every flatbuffers node of a Data Layer recording, converted with the
recorded type schemas and the node's readType from the REST recording. Needs the Data Layer library (smtest):

    python3 dl_json.py dl.jsonl rest.txt          (rewrites dl.jsonl)
"""
import base64
import json
import sys

import ctrlxdatalayer
from ctrlxdatalayer.variant import Result, Variant

dl_path, rest_path = sys.argv[1], sys.argv[2]
refs = {}
for line in open(rest_path, encoding="utf-8"):
    d = json.loads(line)
    if d.get("metadata"):
        m = json.loads(d["metadata"])["value"]
        for r in m.get("references", []):
            if r["type"] == "readType":
                refs[d["path"]] = r["targetAddress"]
for a in ("input", "output"):          # realtime area nodes served by the library
    base = f"fieldbuses/ethercat/master/instances/ethercatmaster/realtime_data/{a}"
    refs.setdefault(base + "/info", "types/datalayer/memory")
    refs.setdefault(base + "/map", "types/datalayer/memory_map")

recs = [json.loads(line) for line in open(dl_path, encoding="utf-8")]
types = {r["path"]: base64.b64decode(r["fbs"]) for r in recs if r["kind"] == "type" and r.get("fbs")}
system = ctrlxdatalayer.system.System("")
system.start(False)
conv = system.json_converter()
done = failed = 0
for r in recs:
    if r["kind"] != "node" or not r.get("fbs"):
        continue
    t = refs.get(r["path"])
    if t not in types:
        failed += 1
        print("no type for", r["path"], t)
        continue
    with Variant() as data, Variant() as ty:
        data.set_flatbuffers(bytearray(base64.b64decode(r["fbs"])))
        ty.set_flatbuffers(bytearray(types[t]))
        res, j = conv.converter_generate_json_complex(data, ty, -1)
        with j:
            if res == Result.OK:
                r["json_value"] = json.loads(j.get_string())
                r["type"] = t
                done += 1
            else:
                failed += 1
                print("not convertible:", r["path"], res)
with open(dl_path, "w", encoding="utf-8") as f:
    for r in recs:
        f.write(json.dumps(r) + "\n")
system.stop(False)
print(f"converted {done}, failed {failed}")
