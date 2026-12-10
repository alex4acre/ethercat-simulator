#!/usr/bin/env python3
"""Read-only recording of what the ctrlX EtherCAT master publishes (port of dump-ecat-master.ps1).
One login, GET only. Writes one JSON object per line."""
import json, ssl, sys, time, urllib.parse, urllib.request
from collections import deque

CTRLX = sys.argv[1] if len(sys.argv) > 1 else "https://192.168.7.22"
OUT = sys.argv[2] if len(sys.argv) > 2 else "ecat-master.txt"
MAX_NODES, MAX_VALUE = 5000, 20000
CTX = ssl._create_unverified_context()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=CTX))
started = time.time()


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with OPENER.open(req, timeout=15) as r:
            return str(r.status), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return str(e.code), e.read().decode("utf-8", "replace")
    except Exception as e:
        return "000", f"{type(e).__name__}: {e}"


code, body = http("POST", f"{CTRLX}/identity-manager/api/v2/auth/token",
                  json.dumps({"name": "boschrexroth", "password": "boschrexroth"}).encode(),
                  {"Content-Type": "application/json"})
try:
    TOKEN = json.loads(body)["access_token"]
except Exception:
    sys.exit(f"login failed: {code} {body}")
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def get(url):
    return http("GET", url, headers=AUTH)


def esc(node):
    return "/".join(urllib.parse.quote(p, safe="") for p in node.split("/"))


def node_url(node, typ=""):
    return f"{CTRLX}/automation/api/v2/nodes/{esc(node)}" + (f"?type={typ}" if typ else "")


def clip(text, n=MAX_VALUE):
    return text if len(text) <= n else text[:n] + f" ...[clipped, {len(text)} chars]"


records = []


def add(section, path, **fields):
    records.append(json.dumps({"section": section, "path": path, **fields}))


def children(node):
    _, b = get(node_url(node, "browse"))
    try:
        return b, list(json.loads(b)["value"])
    except Exception:
        return b, []


areas = set()


def add_area(node):
    if node in areas:
        return
    _, info = get(node_url(node + "/info"))
    if '"accessType"' not in info:
        return
    areas.add(node)
    print("  RT area:", node, flush=True)
    mc, mp = get(node_url(node + "/map"))
    add("rtarea", node, info=info, map_code=mc, map=mp,
        maps_custom=clip(get(node_url(node + "/maps-custom"))[1], 5000),
        copy_status=clip(get(node_url(node + "/realtime-copy/status"))[1], 5000),
        metadata=get(node_url(node, "metadata"))[1])


# 1. system
print("1/6 system", flush=True)
for u in ["/automation/api/v2/nodes/system/typeplate", "/system/api/v1/typeplate", "/package-manager/api/v1/packages"]:
    c, b = get(CTRLX + u)
    add("system", u, code=c, body=clip(b, 60000))

# 2. master tree
print("2/6 master tree", flush=True)
ref_types, count = set(), 0
q = deque(["fieldbuses/ethercat"])
while q and count < MAX_NODES:
    node = q.popleft()
    count += 1
    if count % 100 == 0:
        print(f"  [{count}] {node}", flush=True)
    braw, kids = children(node)
    mc, mb = get(node_url(node, "metadata"))
    meta = None
    try:
        meta = json.loads(mb)["value"]
    except Exception:
        pass
    for ref in (meta or {}).get("references", []) or []:
        t = str(ref.get("targetAddress", ""))
        if t.startswith("types/"):
            ref_types.add(t)
    fields = {"browse": clip(braw), "metadata": clip(mb)}
    import re
    plain = bool(meta and (meta.get("operations") or {}).get("read")) \
        and not re.search(r"/device_access(/|$)", node) and not re.search(r"(?i)scan|eeprom", node)
    if plain:
        rc, rb = get(node_url(node))
        fields.update(read_code=rc, read=clip(rb))
    add("master", node, **fields)
    if "info" in kids and "map" in kids:
        add_area(node)
    q.extend(f"{node}/{k}" for k in kids)
add("master-summary", "fieldbuses/ethercat", nodes=count, left_unread=len(q))

base = "fieldbuses/ethercat/master/instances/ethercatmaster"
num = 0
try:
    num = int(json.loads(get(node_url(base + "/admin/fieldbus_status/num_connected_slaves"))[1])["value"]["numSlaves"])
except Exception:
    pass
print(f"  online info for {num} devices", flush=True)
form = None
for pos in range(min(num, 64)):
    arg = json.dumps({"type": "object", "value": {"request": {"addressType": "autoincrement", "address": (-pos) & 0xFFFF}}})
    enc = urllib.parse.quote(arg, safe="")
    ok = False
    for t in ([form] if form else ["?data=<data>", "?type=read&data=<data>"]):
        c, b = get(f"{CTRLX}/automation/api/v2/nodes/{esc(base + '/device_access/slave_online_info')}" + t.replace("<data>", enc))
        add("online-info", base + "/device_access/slave_online_info", position=pos, form=t, argument=arg, code=c, body=clip(b))
        if c == "200":
            form, ok = t, True
            break
    if not ok:
        break

# 3. RT areas elsewhere
print("3/6 RT areas", flush=True)
walked = 0
q2 = deque((r, 0) for r in ["motion", "plc", "devices", "scheduler", "fieldbuses", "datalayer"])
while q2 and walked < 3000:
    node, depth = q2.popleft()
    if node.startswith("fieldbuses/ethercat"):
        continue
    walked += 1
    _, kids = children(node)
    if "info" in kids and "map" in kids:
        add_area(node)
        continue
    if depth >= 6:
        continue
    for k in kids:
        if re.match(r"^\d+$|^signal_\d+$", k) or k in ("histogram", "access", "data", "types"):
            continue
        q2.append((f"{node}/{k}", depth + 1))
add("rtarea-summary", "", walked=walked, areas=len(areas))

# 4. RT users
print("4/6 RT users", flush=True)
for n in ["datalayer/nodesrt", "datalayer/realtime-copy/copy-lists", "datalayer/realtime/broker/settings"]:
    c, b = get(node_url(n))
    add("rtusers", n, code=c, read=clip(b, 60000), browse=clip(children(n)[0]))

# 5. types
print(f"5/6 {len(ref_types)} types", flush=True)
for t in sorted(ref_types):
    c, b = get(node_url(t))
    add("type", t, code=c, read=clip(b))

# 6. MOTION + devices
print("6/6 MOTION + devices", flush=True)
for n in ["motion/state/opstate", "motion/cfg"]:
    c, b = get(node_url(n))
    add("motion", n, code=c, read=clip(b, 60000))
for a in children("motion/axs")[1]:
    for n in [f"motion/axs/{a}/cfg", f"motion/axs/{a}/state/opstate"]:
        c, b = get(node_url(n))
        add("motion", n, code=c, read=clip(b, 60000))
    add("motion", f"motion/axs/{a}/cfg (browse)", browse=children(f"motion/axs/{a}/cfg")[0])
dc = 0
q3 = deque([("devices", 0)])
while q3 and dc < 600:
    node, depth = q3.popleft()
    dc += 1
    braw, kids = children(node)
    c, b = get(node_url(node))
    add("devices", node, browse=clip(braw, 5000), read_code=c, read=clip(b, 5000))
    if depth < 4:
        q3.extend((f"{node}/{k}", depth + 1) for k in kids)

with open(OUT, "w") as f:
    f.write("\n".join(records) + "\n")
print(f"Done in {(time.time() - started) / 60:.1f} min: {count} master nodes, {len(areas)} RT areas, "
      f"{len(ref_types)} types; {len(records)} lines -> {OUT}")
