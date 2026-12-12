# SPDX-License-Identifier: MIT

"""TCP for the simulated devices: the core opens the ports a module declares (module.json "tcp": [35021]) and
passes the bytes on (net_open / net_data / net_close). What the bytes mean is the module's business.

Each device has its own loopback address, 127.0.<n>.<n> by bus position, so every drive can use the same port and
nothing is reachable from outside the ctrlX (these protocols have no login). Other apps on the same ctrlX reach it:
DRIVE Connect connects to an address from its connections file.
"""

import socket
import threading

MAX_PORTS = 4
MAX_CONNECTIONS = 8              # per port
RECEIVE = 65536


def device_ip(pos: int) -> str:
    return f"127.0.{1 + pos // 250}.{1 + pos % 250}"


def ports(manifest: dict) -> list:
    """The ports a module asks for; raises ValueError for anything but a few unprivileged port numbers."""
    p = manifest.get("tcp") or []
    if not isinstance(p, list) or len(p) > MAX_PORTS or \
            any(isinstance(x, bool) or not isinstance(x, int) or not 1024 <= x <= 65535 for x in p):
        raise ValueError(f'"tcp" must be a list of up to {MAX_PORTS} port numbers from 1024 to 65535')
    return p


class Port:
    """One listening port of one device."""

    def __init__(self, run, address: str, port: int, lock, log):
        self.run, self.address, self.port, self.lock, self.log = run, address, port, lock, log
        self.closed = False
        self.error = ""
        self.conns = {}                # number -> socket
        self.next = 1
        self.sock = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((address, port))
            s.listen(MAX_CONNECTIONS)
            self.sock = s
            self.port = s.getsockname()[1]
        except OSError as e:
            s.close()
            self.error = f"{address}:{port}: {e.strerror or e}"
            log(f"{run.device.name}: cannot listen on {self.error}")
            return
        self.thread = threading.Thread(target=self._accept, name=f"net-{address}", daemon=True)
        self.thread.start()

    def info(self) -> dict:
        return {"address": self.address, "port": self.port, "connections": len(self.conns),
                "status": self.error or ("closed" if self.closed else "off in Init" if self.run.al == 1 else "listening")}

    def drop(self):
        """End the open connections (the device went to Init); new ones are refused until it leaves Init."""
        for s in list(self.conns.values()):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self):
        while not self.closed:
            try:
                c, peer = self.sock.accept()
            except OSError:
                return
            with self.lock:
                if self.closed or self.run.status != "running" or self.run.al == 1 or len(self.conns) >= MAX_CONNECTIONS:
                    c.close()
                    continue
                n, self.next = self.next, self.next + 1
                self.conns[n] = c
            threading.Thread(target=self._serve, args=(n, c), name=f"net-{self.address}-{n}", daemon=True).start()

    def _serve(self, n, c):
        # every module call is under the simulator's lock: the bus cycle uses the same instance
        try:
            c.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.closed:
                    return
                self.run.inst.net_open(n)
            while True:
                data = c.recv(RECEIVE)
                if not data:
                    return
                with self.lock:
                    if self.closed or self.run.status != "running":
                        return
                    reply = self.run.inst.net_data(n, data)
                if reply:
                    c.sendall(reply)
        except OSError:
            pass                           # the client went away, or close() below
        except Exception as e:             # ModuleError: this connection ends, the device goes on
            self.log(f"{self.run.device.name}: connection closed: {e}")
        finally:
            with self.lock:
                self.conns.pop(n, None)
                if not self.closed and self.run.status == "running":
                    try:
                        self.run.inst.net_close(n)
                    except Exception:
                        pass
            c.close()

    def close(self):
        with self.lock:                    # afterwards no thread calls the module any more
            self.closed = True
            conns = list(self.conns.values())
        for s in conns + ([self.sock] if self.sock else []):
            try:
                s.shutdown(socket.SHUT_RDWR)    # wakes accept() / recv()
            except OSError:
                pass
        if self.sock:
            self.sock.close()
            if self.thread is not threading.current_thread():
                self.thread.join(1)
