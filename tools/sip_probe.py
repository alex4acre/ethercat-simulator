#!/usr/bin/env python3
"""S/IP (Sercos Internet Protocol) probe: a fake drive for DRIVE Connect, run on any PC the core can reach.

Spike for the ecat-sim NEXT BUILD list item 4, before anything goes into the snap: see what DRIVE Connect sends
to a drive and whether it reads a parameter from us. Logs every TCP/UDP message (hex + decoded) to a JSON-lines
file. Answers:
  Connect (63), Ping (65), ReadOnlyData (71), ReadEverything (69), ReadDescription (73), ReadDataState (87);
  position S-0-0051 and S-0-0386 LIVE (ramps at --speed units/s from the .par value);
  every other parameter from the .par (--par), WriteData (83) changes it in memory only; unknown IDN -> Exception 4 / 0x1001; other message types
  -> Exception 3 (unknown message type).
Wire format from github.com/philippseith/gosip (sip package): little-endian, header = TransactionID u32 +
MessageType u32, no length prefix. Not verified against the Sercos spec.

    python3 tools/sip_probe.py [--par file.par] [--port 35021] [--log sip-log.jsonl] [--speed 10]
"""

import argparse
import json
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import par_to_soe  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PAR = os.path.join(HERE, "..", "app", "data", "devices", "ctrlX_DRIVE_XCS2_F_H_SoE_", "par.par")

NAMES = {61: "SupportedUDPServices", 63: "Connect", 65: "Ping", 67: "Exception", 68: "Busy", 69: "ReadEverything",
         71: "ReadOnlyData", 73: "ReadDescription", 75: "WriteName", 77: "WriteAttribute", 79: "WriteUnit",
         81: "WriteMinMax", 83: "WriteData", 85: "WriteDataBits", 87: "ReadDataState", 89: "Nameplate",
         91: "Browse", 93: "Identify", 95: "SetIP", 97: "Reset", 101: "Watchdog", 103: "Interfaces",
         105: "Slaves", 107: "BrowseOnSlaveInterface", 109: "ReadSegment", 113: "RemoteService"}
REQ_BODY = {63: 12, 65: 0, 69: 8, 71: 8, 73: 8, 83: 12, 87: 8}       # fixed request body sizes we understand
SUPPORTED = sorted(REQ_BODY)
LIVE = {51, 386}                                              # S-0-0051, S-0-0386: position feedback

lock = threading.Lock()
log_file = None
counts = {}


def idn_text(n: int) -> str:
    low = n & 0xFFFF
    s = f"{'P' if low & 0x8000 else 'S'}-{(low >> 12) & 7}-{low & 0xFFF:04d}"
    if n >> 16:
        s += f".{n >> 24}.{(n >> 16) & 0xFF}"
    return s


def log(entry: dict):
    entry = {"t": round(time.time(), 3), **entry}
    with lock:
        log_file.write(json.dumps(entry) + "\n")
        log_file.flush()
    print(" ".join(f"{k}={v}" for k, v in entry.items() if k != "hex")[:200], flush=True)


class Params:
    def __init__(self, par: str, speed: float):
        self.recs = {}
        self.speed = speed
        self.t0 = time.time()
        if par and os.path.exists(par):
            for r in par_to_soe.convert(par, 0):
                if "value" in r:
                    a = r["attribute"]
                    r["attribute"] = int.from_bytes(bytes(a), "little") if isinstance(a, list) else a
                    self.recs[r["idn"]] = r
        log({"event": "params", "par": par, "count": len(self.recs)})

    extra_file = None

    def extra(self, idn: int):
        """Answers from the --extra JSON file (re-read on every request): {"S-0-1300.0.9": "text" | [bytes]}."""
        if not self.extra_file or not os.path.exists(self.extra_file):
            return None
        try:
            table = json.load(open(self.extra_file))
        except ValueError:
            return None
        for key, val in table.items():
            if par_to_soe.idn_number(key) == idn:
                if isinstance(val, str):
                    t = val.encode()
                    data, attr = struct.pack("<HH", len(t), len(t)) + t, 0x00440001   # text list, display text
                else:
                    data, attr = bytes(val), 0x00020001
                return {"idn": idn, "attribute": attr, "value": list(data), "name": [], "unit": [], "min": [],
                        "max": []}
        return None

    def get(self, idn: int):
        r = self.extra(idn) or self.recs.get(idn)
        if r is None and (idn & 0xFFFF) in LIVE and not idn >> 16:
            r = {"idn": idn, "attribute": 0x00220002 | (4 << 24), "value": [0, 0, 0, 0], "name": [], "unit": [],
                 "min": [], "max": []}
        return r

    def value(self, r) -> bytes:
        v = bytes(r["value"])
        if (r["idn"] & 0xFFFF) in LIVE and not r["idn"] >> 16 and len(v) == 4:
            dec = (r["attribute"] >> 24) & 0xF
            start = struct.unpack("<i", v)[0]
            v = struct.pack("<i", int(start + self.speed * (time.time() - self.t0) * 10 ** dec) & 0x7FFFFFFF)
        return v


def text(elem) -> bytes:
    """SoE name/unit element (2 bytes actual + 2 bytes max length + text) -> the text bytes."""
    b = bytes(elem or [])
    return b[4:4 + struct.unpack("<H", b[:2])[0]] if len(b) >= 4 else b


def mm(elem) -> bytes:
    return (bytes(elem or []) + bytes(8))[:8]


def exception(tid: int, common: int, specific: int = 0) -> bytes:
    return struct.pack("<IIHI", tid, 67, common, specific)


def answer(params: Params, tid: int, mtype: int, body: bytes):
    """-> (response bytes, decoded text)"""
    if mtype == 63:
        ver, busy, lease = struct.unpack("<III", body)
        resp = struct.pack("<IIIIII", tid, 64, 1, busy, lease, len(SUPPORTED)) + struct.pack(
            f"<{len(SUPPORTED)}I", *SUPPORTED)
        return resp, f"version {ver} busy {busy} ms lease {lease} ms"
    if mtype == 65:
        return struct.pack("<II", tid, 66), ""
    slave_index, slave_ext, idn = struct.unpack("<HHI", body[:8])
    what = f"slave {slave_index}.{slave_ext} {idn_text(idn)}"
    r = params.get(idn)
    if r is None:
        return exception(tid, 4, 0x1001), what + " -> not found"
    attr = r["attribute"]
    if mtype == 83:                                           # WriteData: kept in memory until the probe stops
        r["value"] = list(body[12:])
        params.recs[idn] = r
        return struct.pack("<II", tid, 84), f"{what} <- {body[12:].hex()}"
    if mtype == 87:
        return struct.pack("<IIH", tid, 88, 0), what
    data = params.value(r)
    name, unit = text(r.get("name")), text(r.get("unit"))
    if mtype == 71:
        return struct.pack("<IIII", tid, 72, attr, len(data)) + data, f"{what} -> {data.hex()}"
    if mtype == 73:
        head = struct.pack("<IIHHIH", tid, 74, 0x3E, len(name), attr, len(unit))
        return head + mm(r.get("min")) + mm(r.get("max")) + struct.pack("<I", 0) + name + unit, what
    if mtype == 69:
        head = struct.pack("<IIHHHIH", tid, 70, 0x7F, 0, len(name), attr, len(unit))
        tail = struct.pack("<II", 0, len(data))
        return head + mm(r.get("min")) + mm(r.get("max")) + tail + name + unit + data, f"{what} -> {data.hex()}"
    return exception(tid, 3), what


def recv_exact(conn, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def serve_tcp(conn, addr, params: Params):
    peer = f"{addr[0]}:{addr[1]}"
    log({"event": "tcp-open", "peer": peer})
    try:
        while True:
            head = recv_exact(conn, 8)
            tid, mtype = struct.unpack("<II", head)
            name = NAMES.get(mtype, str(mtype))
            counts[name] = counts.get(name, 0) + 1
            if mtype not in REQ_BODY:
                conn.settimeout(0.2)
                try:
                    rest = conn.recv(65536)
                except socket.timeout:
                    rest = b""
                conn.settimeout(None)
                log({"event": "tcp-unknown", "peer": peer, "tid": tid, "type": name, "hex": (head + rest).hex()})
                conn.sendall(exception(tid, 3))
                continue
            body = recv_exact(conn, REQ_BODY[mtype])
            if mtype == 83:                                   # + DataLength bytes of data
                body += recv_exact(conn, min(struct.unpack("<I", body[8:12])[0], 0xFFFF))
            resp, decoded = answer(params, tid, mtype, body)
            log({"event": "tcp", "peer": peer, "tid": tid, "type": name, "req": decoded,
                 "hex": (head + body).hex(), "resp": resp[:64].hex()})
            conn.sendall(resp)
    except (ConnectionError, OSError) as e:
        log({"event": "tcp-close", "peer": peer, "why": str(e)})
    finally:
        conn.close()


def serve_udp(port: int):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    while True:
        data, addr = s.recvfrom(65536)
        tid, mtype = struct.unpack("<II", data[:8]) if len(data) >= 8 else (0, 0)
        log({"event": "udp", "peer": f"{addr[0]}:{addr[1]}", "tid": tid, "type": NAMES.get(mtype, str(mtype)),
             "hex": data.hex()})


def main():
    global log_file
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--par", default=DEFAULT_PAR)
    ap.add_argument("--port", type=int, default=35021)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--log", default="sip-log.jsonl")
    ap.add_argument("--extra", default="", help="JSON {IDN: text or byte list}, re-read on every request")
    ap.add_argument("--speed", type=float, default=10.0, help="position ramp, units/s")
    a = ap.parse_args()
    log_file = open(a.log, "a")
    params = Params(a.par, a.speed)
    params.extra_file = a.extra
    threading.Thread(target=serve_udp, args=(a.port,), daemon=True).start()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((a.bind, a.port))
    srv.listen(8)
    log({"event": "listen", "bind": a.bind, "port": a.port})
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=serve_tcp, args=(conn, addr, params), daemon=True).start()


if __name__ == "__main__":
    main()
