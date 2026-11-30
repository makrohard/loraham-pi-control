#!/usr/bin/env python3
"""LHPC's node RPC client (lhpc/data/scripts/rns-node-rpc.py) speaks the PINNED Reticulum's wire.

    check-node-rpc.py <python of a venv with the pinned Reticulum>

RNS's RPC between a shared instance and its clients is internal, not a documented interface, so the unit tests'
fake cannot prove it. This starts the pinned `rnsd` on a throwaway loopback config (tcp shared instance, ports from
the OS; an ENABLED TCPServerInterface `Marker r1` stands for the owner's radio, a DISABLED `Marker r9` for a member)
and asks it through the client as LHPC does (`<python> -I <client> <config dir> <call> [<name>]`): the list names
`Marker r1` up; `Marker r9` attaches (listed), reloads, detaches (gone); a foreign `rpc_key` is no answer (exit 2).
Then, with the instance stopped and its shared port held (bound, never listening): the client is no answer and
brought nothing up (the marker's port refuses connections). The pinned `rnstatus -j` in that state is logged, not
asserted (it starts an instance of its own there: the reason LHPC does not use it).

The lab's path-request client (testlab/lhpc_testlab/data/rns-path-request.py, the release lane's) on the same node:
an ENABLED TCPClientInterface `Marker r2` dials a listener of this script, so any instance that brings the config's
interfaces up connects to it, however briefly it lives. Node up: the node dialled it (the probe sees an instance); the
client attaches, and its path request leaves the node on `Marker r1` while it stays attached (the destination's bytes
arrive on a connection to it). Node stopped, port free and port held: the client is not attached (exit 2) and
`Marker r2` was never dialled while it ran. The pinned `rnpath` on the held port is logged, not asserted. Every client
run has one deadline (CALL_S): on expiry it is killed and reaped and its check fails. Exit 1 names the failed check;
the last line counts the checks.
"""
from __future__ import annotations

import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLIENT = REPO / "lhpc" / "data" / "scripts" / "rns-node-rpc.py"
PATH_CLIENT = REPO / "testlab" / "lhpc_testlab" / "data" / "rns-path-request.py"
SENT = "path request sent through the node"     # PATH_CLIENT's line once it sent the request
START_S = 60.0                                 # the node's start, until the client lists its interfaces
CALL_S = 20.0                                  # one client or rnstatus call (= reticulum_members.TIMEOUT_S)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _config(conf: Path, shared: int, control: int, r1: int, r9: int, r2: int, rpc_key: str = "") -> None:
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "config").write_text("\n".join([
        "[reticulum]", "  enable_transport = No", "  share_instance = Yes", "  shared_instance_type = tcp",
        f"  shared_instance_port = {shared}", f"  instance_control_port = {control}",
        "  panic_on_interface_error = No", *([f"  rpc_key = {rpc_key}"] if rpc_key else []), "",
        "[logging]", "  loglevel = 4", "",
        "[interfaces]",
        "  [[Marker r1]]", "    type = TCPServerInterface", "    enabled = yes", "    listen_ip = 127.0.0.1",
        f"    listen_port = {r1}",
        "  [[Marker r9]]", "    type = TCPServerInterface", "    enabled = no", "    listen_ip = 127.0.0.1",
        f"    listen_port = {r9}",
        "  [[Marker r2]]", "    type = TCPClientInterface", "    enabled = yes", "    target_host = 127.0.0.1",
        f"    target_port = {r2}", ""]))


def _client(python: str, conf: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([python, "-I", str(CLIENT), str(conf), *args], capture_output=True, text=True,
                          timeout=CALL_S, check=False)


def _listed(res: subprocess.CompletedProcess) -> dict:
    """{interface name: status} of an interface_stats answer."""
    return {i["name"]: i["status"] for i in json.loads(res.stdout)["interfaces"]}


def _marker(listed: dict, name: str):
    """The status of the TCPServerInterface `name` (it prints itself as TCPServerInterface[<name>/<ip>:<port>])."""
    return next((up for n, up in listed.items() if n.startswith(f"TCPServerInterface[{name}/")), None)


class Dialled:
    """A listener `Marker r2` dials: it counts every connection (an instance that brought the interface up)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.count, self.conns = 0, []

    def drain(self, wait: float = 0.0) -> int:
        """Accepts every connection already made (a loopback connect is complete before the connecting side goes on,
        so one made by a client that has exited is waiting here), waiting up to `wait` s for the first; the count."""
        while select.select([self.sock], [], [], wait)[0]:
            conn, _ = self.sock.accept()
            self.conns.append(conn)                  # kept open: the node does not re-dial
            self.count += 1
            wait = 0.0
        return self.count

    def close(self) -> None:
        self.sock.close()
        for conn in self.conns:
            conn.close()


def _path_request(python: str, conf: Path, client: Path, dest: bytes, while_attached=None):
    """The lab's path-request client on `conf` -> (sent, rc, stderr, expired). `while_attached(end)` runs once it
    printed SENT, before its stdin is closed. One deadline (CALL_S from launch) over the whole run: on expiry the client
    is killed, and `while_attached` waits until the same `end`."""
    end = time.monotonic() + CALL_S
    proc = subprocess.Popen([python, "-I", str(PATH_CLIENT), str(conf), str(CLIENT), str(client), dest.hex()],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    expired = []
    timer = threading.Timer(CALL_S, lambda: (expired.append(True), proc.kill()))
    timer.start()
    try:
        sent = any(line.rstrip("\n") == SENT for line in proc.stdout)
        if sent and while_attached:
            while_attached(end)
    finally:
        _, err = proc.communicate()                  # closes stdin, reaps (the timer kills a client that hangs)
        timer.cancel()
    return sent, proc.returncode, err, bool(expired)


def _arrives(conn: socket.socket, data: bytes, end: float) -> bool:
    """Whether `data` arrives on `conn` by `end` (read until it is in the stream, the peer closes, or the end)."""
    seen = b""
    while data not in seen and (left := end - time.monotonic()) > 0:
        conn.settimeout(left)
        try:
            chunk = conn.recv(4096)
        except OSError:
            return False
        if not chunk:
            return False
        seen += chunk
    return data in seen


def _dest() -> bytes:
    """A random destination with no HDLC flag/escape byte (0x7e, 0x7d), so its bytes appear as-is on a TCP marker."""
    while True:
        d = os.urandom(16)
        if 0x7E not in d and 0x7D not in d:
            return d


def _refuses(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(5)
        return s.connect_ex(("127.0.0.1", port)) != 0


class Check:
    def __init__(self):
        self.n = 0

    def __call__(self, ok: bool, what: str, res: subprocess.CompletedProcess | None = None) -> None:
        if not ok:
            got = f" (rc {res.returncode}, stdout {res.stdout.strip()!r}, stderr {res.stderr.strip()[-400:]!r})" if res else ""
            raise SystemExit(f"node-rpc check FAILED: {what}{got}")
        self.n += 1
        print(f"ok {self.n}: {what}", flush=True)


def _stop(node: subprocess.Popen) -> None:
    if node.poll() is None:
        node.terminate()
        try:
            node.wait(10)
        except subprocess.TimeoutExpired:
            node.kill()
            node.wait(10)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    python = argv[0]
    rnsd, rnstatus = str(Path(python).with_name("rnsd")), str(Path(python).with_name("rnstatus"))
    rnpath = str(Path(python).with_name("rnpath"))
    check = Check()
    work = Path(tempfile.mkdtemp(prefix="node-rpc-"))
    shared, control, r1, r9 = (_free_port() for _ in range(4))
    conf, client = work / "node", work / "path-client"
    dial = Dialled()
    _config(conf, shared, control, r1, r9, dial.port)
    node = subprocess.Popen([rnsd, "--config", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + START_S
        while ((res := _client(python, conf, "interface_stats")).returncode != 0 and node.poll() is None
               and time.monotonic() < deadline):
            time.sleep(0.5)
        check(res.returncode == 0, f"rnsd answers within {START_S:.0f} s", res)
        check(_marker(_listed(res), "Marker r1") is True, "the list names Marker r1 up", res)
        check(_marker(_listed(res), "Marker r9") is None, "the disabled Marker r9 is not listed", res)
        res = _client(python, conf, "attach_interface", "Marker r9")
        check(res.returncode == 0 and res.stdout == "Interface Marker r9 was attached\n", "attach Marker r9", res)
        res = _client(python, conf, "interface_stats")
        check(_marker(_listed(res), "Marker r9") is not None, "Marker r9 listed after its attach", res)
        res = _client(python, conf, "reload_interface", "Marker r9")
        check(res.returncode == 0 and res.stdout == "Interface Marker r9 was reloaded\n", "reload Marker r9", res)
        res = _client(python, conf, "detach_interface", "Marker r9")
        check(res.returncode == 0 and res.stdout == "Interface Marker r9 was detached\n", "detach Marker r9", res)
        res = _client(python, conf, "interface_stats")
        check(_marker(_listed(res), "Marker r9") is None, "Marker r9 gone after its detach", res)
        foreign = work / "foreign"
        _config(foreign, shared, control, r1, r9, dial.port, rpc_key=os.urandom(32).hex())
        res = _client(python, foreign, "interface_stats")
        check(res.returncode == 2 and res.stdout == "", "a foreign rpc_key is no answer", res)
        bare = work / "bare"                            # no rpc_key and no transport identity: RNS logs, we print none
        _config(bare, shared, control, r1, r9, dial.port)
        res = _client(python, bare, "interface_stats")
        check(res.returncode == 2 and res.stdout == "", "no transport identity is no answer, nothing on stdout", res)
        # the lab's path-request client, node up: the probe sees an instance; the request leaves the node on Marker r1
        check(dial.drain(CALL_S) >= 1, "the node dialled Marker r2 (the dial-out probe sees an instance bring it up)")
        deadline = time.monotonic() + CALL_S
        with socket.create_connection(("127.0.0.1", r1), timeout=5) as peer:
            def serves():                       # the node registered the connection as an interface of its own
                return any("Client on Marker r1" in n for n in _listed(_client(python, conf, "interface_stats")))
            while not (served := serves()) and time.monotonic() < deadline:
                time.sleep(0.2)
            check(served, "the node serves a connection on Marker r1")
            dest, arrived = _dest(), []
            sent, rc, err, expired = _path_request(python, conf, client, dest,
                                                   lambda end: arrived.append(_arrives(peer, dest, end)))
        check(not expired, f"the path-request client ended within {CALL_S:.0f} s (node up)")
        check(sent and rc == 0, f"node up: the path-request client attached and sent (rc {rc}, {err.strip()[-200:]!r})")
        check(arrived == [True], "node up: the path request left the node on Marker r1 while the client was attached")
    finally:
        _stop(node)
    before = dial.drain()                                 # the port free: the node is gone, nothing holds the port
    sent, rc, err, expired = _path_request(python, conf, client, _dest())
    check(not expired, f"the path-request client ended within {CALL_S:.0f} s (port free)")
    check(not sent and rc == 2 and "not attached" in err, f"port free: the path-request client is not attached (rc {rc})")
    check(dial.drain() == before, "port free: Marker r2 never dialled while the path-request client ran")
    with socket.socket() as held:                       # the shared port taken, refusing connections
        held.bind(("127.0.0.1", shared))
        check(_refuses(control) and _refuses(r1), "the node is gone: its control and marker ports refuse")
        res = _client(python, conf, "interface_stats")
        check(res.returncode == 2 and res.stdout == "", "the held port: the client is no answer", res)
        check(_refuses(r1), "the held port: the client brought no interface up (Marker r1 refuses)")
        before = dial.drain()
        sent, rc, err, expired = _path_request(python, conf, client, _dest())
        check(not expired, f"the path-request client ended within {CALL_S:.0f} s (port held)")
        check(not sent and rc == 2 and "not attached" in err,
              f"the held port: the path-request client is not attached (rc {rc})")
        check(dial.drain() == before, "the held port: Marker r2 never dialled while the path-request client ran")
        before = dial.drain()
        try:
            old = subprocess.run([rnpath, "--config", str(conf), "-w", "1", _dest().hex()], capture_output=True,
                                 text=True, timeout=CALL_S, check=False)
            print(f"logged, not asserted: the pinned rnpath -w 1 on the held port: rc {old.returncode}, Marker r2 "
                  f"dialled {dial.drain() - before}x while it ran", flush=True)
        except subprocess.TimeoutExpired:
            print(f"logged, not asserted: the pinned rnpath -w 1 on the held port: no end within {CALL_S:.0f} s",
                  flush=True)
        try:
            old = subprocess.run([rnstatus, "--config", str(conf), "-j"], capture_output=True, text=True,
                                 timeout=CALL_S, check=False)
            print(f"logged, not asserted: the pinned rnstatus -j on the held port: rc {old.returncode}, "
                  f"lists Marker r1: {'Marker r1' in old.stdout}", flush=True)
        except subprocess.TimeoutExpired:
            print("logged, not asserted: the pinned rnstatus -j on the held port: no end within "
                  f"{CALL_S:.0f} s", flush=True)
    dial.close()
    shutil.rmtree(work, ignore_errors=True)
    print(f"node-rpc check OK - {check.n} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
