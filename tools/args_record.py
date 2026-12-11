#!/usr/bin/env python3
"""Read-only: the master's answers to the device calls that need a device address (as MOTION sends them:
addressType "fixedphysical"), for each device. One login, GET only. Output: JSON lines.

    tools/args_record.py https://<ctrlx> <out.txt> 1001 1002 1003
"""
import json, ssl, sys, urllib.parse, urllib.request

CTRLX, OUT, ADDRS = sys.argv[1], sys.argv[2], [int(a) for a in sys.argv[3:]]
BASE = "fieldbuses/ethercat/master/instances/ethercatmaster/"
CALLS = ["device_access/slave_config_info", "device_access/slave_status", "device_access/slave_online_info",
         "device_access/distributed_clock/config_info", "device_access/distributed_clock/online_info",
         "device_access/slave_variables/config_info", "device_access/eoe/config_info",
         "device_access/modules/config_info", "device_access/aoe/config_info",
         "device_access/coe/profile_channel_info", "admin/fieldbus_statistic/slave/counters",
         "device_access/slave_identification/configured_station_alias/get",
         "device_access/slave_identification/data_word/get",
         "device_access/slave_identification/explicit_device_identification/get"]
CTX = ssl._create_unverified_context()
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=CTX))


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
AUTH = {"Authorization": "Bearer " + json.loads(body)["access_token"]}
with open(OUT, "w") as out:
    for call in CALLS:
        for addr_type in ("fixedphysical", "autoincrement"):
            for i, a in enumerate(ADDRS):
                address = a if addr_type == "fixedphysical" else (-i) & 0xFFFF
                req = {"addressType": addr_type, "address": address}
                arg = json.dumps({"type": "object", "value": {"request": req}})
                c, b = http("GET", f"{CTRLX}/automation/api/v2/nodes/{BASE}{call}?data={urllib.parse.quote(arg)}",
                            headers=AUTH)
                out.write(json.dumps({"call": call, "request": req, "code": c, "body": b}) + "\n")
                print(c, call, addr_type, address, flush=True)
        # the request without an address (as MOTION reads slave_address_mapping)
        arg = json.dumps({"type": "object", "value": {"request": {}}})
        c, b = http("GET", f"{CTRLX}/automation/api/v2/nodes/{BASE}{call}?data={urllib.parse.quote(arg)}", headers=AUTH)
        out.write(json.dumps({"call": call, "request": {}, "code": c, "body": b}) + "\n")
