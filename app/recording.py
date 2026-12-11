# SPDX-License-Identifier: MIT

"""The recorded EtherCAT master: what the probe serves.

app/data/master.jsonl (made by tools/make_recording.py from a read-only recording of a real master):
  {"kind": "type", "path", "bfbs"}                      binary flatbuffers schema (base64) of a type node
  {"kind": "node", "path", "meta", "browse", "refs",    metadata flatbuffers (base64), children, references
   "read_result", "vtype", "fbs" | "json"}              read result name ("OK", "DL_INVALID_ADDRESS"...) and value
  {"kind": "slave", "pos", "online_info"}               slave_online_info response by bus position
  {"kind": "soe", "pos", "idn", "attribute", "value"}   SoE parameter bytes (lists of ints; null: not readable)
  {"kind": "coe-odlist", "pos", "list", "response"}     CoE object list ("all" / "startupParam")
  {"kind": "coe-object", "pos", "index", "response"}    CoE object description
  {"kind": "coe-entry", "pos", "index", "sub", "desc", "value"}  entry description response, value bytes
  {"kind": "call", "call", "pos", "extra", "method",     a device call with an address (e.g. device_access/slave_status),
   "response" | "error"}                                its other request fields, "read" or "write" (method calls the
                                                        master serves on write), and the answer or the error text
  {"kind": "soe-element", "pos", "idn", "element",      other SoE elements (name, unit, minValue, maxValue, dataState):
   "data" | "error"}                                    bytes or the master's error text
"""

import base64
import json


class Recording:

    def __init__(self, path: str):
        self.types = {}           # address -> bfbs bytes
        self.nodes = {}           # address -> dict
        self.slaves = {}          # bus position -> online info response
        self.soe = {}             # (pos, idn) -> {"attribute": bytes|None, "value": bytes|None}
        self.coe_lists = {}       # (pos, listType) -> response
        self.coe_objects = {}     # (pos, index) -> response
        self.coe_entries = {}     # (pos, index, sub) -> {"desc": response|None, "value": bytes|None}
        self.calls = {}           # (call, pos, extra JSON, method) -> {"response": ...} or {"error": text}
        self.soe_elements = {}    # (pos, idn, element) -> {"data": bytes} or {"error": text}
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    self._add(json.loads(line))

    def _add(self, r):
        k = r["kind"]
        if k == "type":
            self.types[r["path"]] = base64.b64decode(r["bfbs"])
        elif k == "node":
            r["meta"] = base64.b64decode(r["meta"]) if r.get("meta") else None
            if r.get("fbs") is not None:
                r["fbs"] = base64.b64decode(r["fbs"])
            self.nodes[r["path"]] = r
        elif k == "slave":
            self.slaves[r["pos"]] = r["online_info"]
        elif k == "soe":
            self.soe[(r["pos"], r["idn"])] = {f: None if r.get(f) is None else bytes(r[f])
                                              for f in ("attribute", "value")}
        elif k == "coe-odlist":
            self.coe_lists[(r["pos"], r["list"])] = r["response"]
        elif k == "coe-object":
            self.coe_objects[(r["pos"], r["index"])] = r["response"]
        elif k == "call":
            self.calls[(r["call"], r["pos"], json.dumps(r.get("extra") or {}, sort_keys=True), r.get("method", "read"))] = r
        elif k == "soe-element":
            self.soe_elements[(r["pos"], r["idn"], r["element"])] = r
        elif k == "coe-entry":
            self.coe_entries[(r["pos"], r["index"], r["sub"])] = {
                "desc": r.get("desc"), "value": None if r.get("value") is None else bytes(r["value"])}

    def ref(self, address: str, kind: str) -> str:
        """The type a node references for kind ("readType", "readInType", "writeInType", ...), or ""."""
        return (self.nodes.get(address) or {}).get("refs", {}).get(kind, "")
