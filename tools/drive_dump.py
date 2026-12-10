#!/usr/bin/env python3
"""Read-only dump of the drives' acyclic data through the EtherCAT master on a ctrlX CORE.
SoE: attribute + value of every IDN (S-0-0017 list of the drive + the XCS2 dictionary).
CoE: object list, descriptions, entry descriptions and values of every readable subindex.
One login, GET only. Output: one JSON object per line."""
import json, ssl, sys, time, urllib.parse, urllib.request

CTRLX, OUT, DICT = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, "/home/boschrexroth/ctrlx-apps/io-config")
from app.soe import parse_dictionary          # noqa: E402

CTX = ssl._create_unverified_context()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=CTX))
BASE = "fieldbuses/ethercat/master/instances/ethercatmaster/device_access/"


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with OPENER.open(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


code, body = http("POST", f"{CTRLX}/identity-manager/api/v2/auth/token",
                  json.dumps({"name": "boschrexroth", "password": "boschrexroth"}).encode(),
                  {"Content-Type": "application/json"})
TOKEN = json.loads(body)["access_token"]
AUTH = {"Authorization": f"Bearer {TOKEN}"}
out = open(OUT, "w")
n = 0


def read_args(node, request):
    global n
    n += 1
    arg = json.dumps({"type": "object", "value": {"request": request}})
    url = f"{CTRLX}/automation/api/v2/nodes/{BASE}{node}?data={urllib.parse.quote(arg)}"
    code, b = http("GET", url, headers=AUTH)
    try:
        j = json.loads(b)
    except Exception:
        j = b
    if code == 200 and isinstance(j, dict):
        return code, j.get("value", {}).get("response", j.get("value"))
    return code, j


def rec(**kw):
    out.write(json.dumps(kw) + "\n")
    out.flush()


def addr(pos):
    return {"addressType": "autoincrement", "address": (-pos) & 0xFFFF}


def soe(pos, idn, flags, length=4096):
    return read_args("soe/parameter", {**addr(pos), "driveNumber": 0, "elementFlags": flags,
                                       "idn": idn, "maxLength": length})


def dump_soe(pos):
    code, r = soe(pos, 17, "value", 65000)           # S-0-0017: IDN list of all operation data
    ids = set()
    if code == 200:
        raw = bytes(r.get("data") or [])
        rec(kind="soe-idnlist", pos=pos, code=code, data=list(raw))
        n_bytes = int.from_bytes(raw[0:2], "little")      # actual length in bytes, IDNs are 2 bytes each
        ids |= {int.from_bytes(raw[i:i + 2], "little") for i in range(4, 4 + n_bytes, 2)}
    else:
        rec(kind="soe-idnlist", pos=pos, code=code, error=r)
    listed = len(ids)
    ids |= set(parse_dictionary(open(DICT, "rb").read()))
    print(f"pos {pos}: {listed} IDNs in S-0-0017, {len(ids)} with the dictionary", flush=True)
    for i, idn in enumerate(sorted(ids)):
        entry = {"kind": "soe", "pos": pos, "idn": idn}
        for flags in ("attribute", "value"):
            c, r = soe(pos, idn, flags)
            entry[flags] = r.get("data") if c == 200 and isinstance(r, dict) else {"code": c, "error": r}
        rec(**entry)
        if i % 200 == 0:
            print(f"  {i}/{len(ids)}", flush=True)


def dump_coe(pos):
    code, r = read_args("coe/object_dictionary_list", {**addr(pos), "listType": "all", "maxElements": 4096})
    rec(kind="coe-odlist", pos=pos, code=code, response=r)
    if code != 200:
        print(f"pos {pos}: no CoE object list ({code})", flush=True)
        return
    indices = r.get("indices") or []
    c, s = read_args("coe/object_dictionary_list", {**addr(pos), "listType": "startupParam", "maxElements": 4096})
    rec(kind="coe-odlist-startup", pos=pos, code=c, response=s)
    print(f"pos {pos}: {len(indices)} CoE objects", flush=True)
    for idx in indices:
        c, d = read_args("coe/object_description", {**addr(pos), "objectIndex": idx, "maxLength": 512})
        rec(kind="coe-object", pos=pos, index=idx, code=c, response=d)
        data = bytes(d.get("data") or []) if c == 200 and isinstance(d, dict) else b""
        maxsub = data[4] if len(data) > 4 else 0     # ETG.1000.6 object description: index, type, maxsub, code
        for sub in range(0, maxsub + 1):
            c, e = read_args("coe/entry_description", {**addr(pos), "objectIndex": idx, "subIndex": sub,
                                                        "valueInfo": 0, "maxLength": 512})
            c2, v = read_args("coe/sdo", {**addr(pos), "objectIndex": idx, "subIndex": sub,
                                          "flags": "noFlags", "maxLength": 1024})
            rec(kind="coe-entry", pos=pos, index=idx, sub=sub, desc_code=c, desc=e, code=c2,
                value=v.get("data") if c2 == 200 and isinstance(v, dict) else v)


t = time.time()
for pos, kind in [(int(p.split(":")[0]), p.split(":")[1]) for p in sys.argv[4:]]:
    dump_soe(pos) if kind == "soe" else dump_coe(pos)
print(f"done: {n} reads in {time.time() - t:.0f} s -> {OUT}")
