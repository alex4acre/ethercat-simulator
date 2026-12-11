#!/usr/bin/env python3
"""Merge the read-only recordings of a real EtherCAT master into app/data/master.jsonl (format: app/recording.py).

    tools/make_recording.py <folder> [<more folders>...]      (out: app/data/master.jsonl)

<folder> holds:
  dl.jsonl           Data Layer client recording (types as bfbs, metadata flatbuffers, values): tools/dl_record.py
  rest.txt           REST recording (metadata JSON with references and operations, values as JSON): ecat_record.py
  online-info.txt    slave_online_info per bus position (REST, JSON lines)
  drives*.txt        SoE parameters and CoE objects per bus position: tools/drive_dump.py (later files win)
  args*.txt          answers to device calls with an address: tools/args_record.py (may be in a later folder)
The first folder holds the master recording; drives*.txt and args*.txt are read from all folders.
"""

import base64
import glob
import json
import os
import sys

src = sys.argv[1]
folders = sys.argv[1:]
out_path = os.path.join(os.path.dirname(__file__), "..", "app", "data", "master.jsonl")
out = []

# REST: references, operations and JSON values of the nodes
rest = {}
for line in open(os.path.join(src, "rest.txt"), encoding="utf-8"):
    d = json.loads(line)
    if d.get("section") in ("master", "rtarea") and d.get("metadata"):
        m = json.loads(d["metadata"])["value"]
        e = rest.setdefault(d["path"], {})
        e["refs"] = {r["type"]: r["targetAddress"] for r in m.get("references", [])
                     if r["type"] in ("readType", "readInType", "readOutType", "writeType", "writeInType",
                                      "writeOutType", "createType", "rtNode")}
        e["ops"] = m.get("operations", {})
    if d.get("section") == "master" and d.get("read_code") == "200" and "...[clipped" not in d["read"]:
        v = json.loads(d["read"])
        rest.setdefault(d["path"], {})["json_value"] = v.get("value")
        rest[d["path"]]["schema"] = v.get("schema", "")
    if d.get("section") == "rtarea":
        for k in ("info", "map"):
            if d.get(k) and d.get(k + "_code", "200") == "200":
                rest.setdefault(d["path"] + "/" + k, {})["json_value"] = json.loads(d[k]).get("value")

# Data Layer client recording: exact bytes
for line in open(os.path.join(src, "dl.jsonl"), encoding="utf-8"):
    d = json.loads(line)
    if d["kind"] == "type":
        if d.get("result") == "OK" and d.get("fbs"):
            out.append({"kind": "type", "path": d["path"], "bfbs": d["fbs"]})
        continue
    r = rest.get(d["path"], {})
    e = {"kind": "node", "path": d["path"], "meta": d.get("meta"), "browse": d.get("browse") or [],
         "refs": r.get("refs", {}), "ops": r.get("ops", {}), "read_result": d.get("read_result"),
         "vtype": d.get("vtype")}
    if d.get("fbs") is not None:
        e["fbs"] = d["fbs"]
        e["json_value"] = d["json_value"] if "json_value" in d else r.get("json_value")   # tools/dl_json.py
    elif d.get("read_result") == "OK":
        j = d.get("json")                        # the converter gives {"type": "uint16", "value": 0}
        e["json"] = j["value"] if isinstance(j, dict) and "value" in j else j
    if d.get("type"):
        e["type"] = d["type"]
    elif r.get("schema"):
        e["type"] = r["schema"]
    out.append(e)

# slaves
for line in open(os.path.join(src, "online-info.txt"), encoding="utf-8"):
    d = json.loads(line)
    if d.get("code") == 200:
        out.append({"kind": "slave", "pos": d["position"],
                    "online_info": json.loads(d["body"])["value"]["response"]})

# drives: SoE + CoE
soe, entries = {}, {}
for f in [x for d in folders for x in sorted(glob.glob(os.path.join(d, "drives*.txt")))]:
    for line in open(f, encoding="utf-8"):
        d = json.loads(line)
        k = d["kind"]
        if k == "soe":
            prev = soe.get((d["pos"], d["idn"]), {})
            cur = {fl: d[fl] if isinstance(d.get(fl), list) else None for fl in ("attribute", "value")}
            soe[(d["pos"], d["idn"])] = {fl: cur[fl] if cur[fl] is not None else prev.get(fl) for fl in cur}
        elif k in ("coe-odlist", "coe-odlist-startup") and d.get("code") == 200:
            out.append({"kind": "coe-odlist", "pos": d["pos"], "list": "all" if k == "coe-odlist" else "startupParam",
                        "response": d["response"]})
        elif k == "coe-object" and d.get("code") == 200:
            out.append({"kind": "coe-object", "pos": d["pos"], "index": d["index"], "response": d["response"]})
        elif k == "coe-entry":
            entries[(d["pos"], d["index"], d["sub"])] = {
                "kind": "coe-entry", "pos": d["pos"], "index": d["index"], "sub": d["sub"],
                "desc": d.get("desc") if d.get("desc_code") == 200 else None,
                "value": d.get("value") if d.get("code") == 200 and isinstance(d.get("value"), list) else None}
for (pos, idn), v in sorted(soe.items()):
    if v["attribute"] is not None or v["value"] is not None:       # the drive has it
        out.append({"kind": "soe", "pos": pos, "idn": idn, **v})
out.extend(entries[k] for k in sorted(entries))

# device calls with an address: real answers (200) and the master's own errors (500); a 400 means the recording
# tool's request lacked fields, so it is not the master's answer and is left out
by_addr = {o["online_info"]["ethercatAddr"]: o["pos"] for o in out if o["kind"] == "slave"}
calls = {}
for f in [x for d in folders for x in sorted(glob.glob(os.path.join(d, "args*.txt")))]:
    for line in open(f, encoding="utf-8"):
        d = json.loads(line)
        req = d["request"]
        if not req or d["code"] not in (200, 500):
            continue
        pos = (-req["address"]) & 0xFFFF if req["addressType"] == "autoincrement" else by_addr.get(req["address"])
        if pos is None:
            continue
        b = json.loads(d["body"])
        if d["code"] == 200:
            calls[(d["call"], pos)] = {"kind": "call", "call": d["call"], "pos": pos, "response": b["value"].get("response"),
                                       "type": b.get("schema", "")}
        else:
            calls.setdefault((d["call"], pos), {"kind": "call", "call": d["call"], "pos": pos,
                                                "error": b.get("detail", "") or b.get("title", "")})
out.extend(calls[k] for k in sorted(calls))

os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
with open(out_path, "w", encoding="utf-8") as f:
    for e in out:
        f.write(json.dumps(e, separators=(",", ":")) + "\n")
kinds = {}
for e in out:
    kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
print(f"{out_path}: {kinds}")
