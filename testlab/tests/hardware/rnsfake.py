"""The kit's Reticulum reads under test (RNSRPC_PY in testlab/hardware/rf-proof.sh): a fake `RNS` package, an RPC server
standing in for a shared instance, and stubs of the pinned command-line clients (rns 1.6.2; captured on 1.6.1, same at
1.6.2) the base read ran. No vendor file is copied: both ends here use the same pack pair; the real wire format is
proved on a real rnsd of the pin. Every file goes under the test's own `base` directory: the fake package, the marks and
the argv log."""
import ast
import hashlib
import json
import multiprocessing.connection as mc
import os
import pathlib
import socket
import sys
import threading

HERE = pathlib.Path(__file__).resolve().parent
OWN = "OWN-INSTANCE-INTERFACES-UP"     # a stub client fell back to an instance of its own: the config's interfaces up
CREATED = "RNS-INSTANCE-CREATED"        # the fake RNS.Reticulum was constructed
# rns 1.6.1 (a real rnsd, captured): what rnpath -t logs (and exits 0 with no row) when the shared instance refuses its RPC key
RPC_FAILED = ("[2026-11-30 02:32:29] [Error]    Shared instance RPC failed while getting known destinations: digest sent "
              "was rejected\n[2026-11-30 02:32:29] [Error]    Shared instance RPC failed while getting path table: digest sent "
              "was rejected")


class ConfigObj(dict):
    """RNS.vendor.configobj's ConfigObj, as far as the kit reads it: `[section]` and `key = value` lines."""
    def __init__(self, path):
        super().__init__()
        sec = None
        for raw in (pathlib.Path(path).read_text().splitlines() if os.path.exists(path) else []):
            line = raw.strip()
            if line.startswith("[") and line.endswith("]"):
                sec = self.setdefault(line[1:-1], {})
            elif "=" in line and sec is not None:
                k, v = line.split("=", 1)
                sec[k.strip()] = v.strip()


def packb(o):                                             # the fake's own wire format: a Python literal
    return repr(o).encode()


def unpackb(b):
    return ast.literal_eval(b.decode())


def hexrep(data, delimit=True):
    return (":" if delimit else "").join(f"{c:02x}" for c in data)


def mark(text):
    with open(os.environ["RNSFAKE_MARKS"], "a") as f:
        f.write(text + "\n")


class Identity:
    def __init__(self, prv):
        self._prv = prv

    def get_private_key(self):
        return self._prv

    @staticmethod
    def from_file(path):
        try:
            return Identity(pathlib.Path(path).read_bytes())
        except OSError:
            return None

    @staticmethod
    def full_hash(data):
        return hashlib.sha256(data).digest()


class Reticulum:
    def __init__(self, *a, **k):
        mark(CREATED)


PACKAGE = {"RNS/__init__.py": "from rnsfake import hexrep, Identity, Reticulum\nfrom . import vendor\n",
           "RNS/vendor/__init__.py": "",
           "RNS/vendor/umsgpack.py": "from rnsfake import packb, unpackb\n",
           "RNS/vendor/configobj.py": "from rnsfake import ConfigObj\n"}


def marks(base):
    p = pathlib.Path(base, "rnsfake-marks")
    return p.read_text().splitlines() if p.exists() else []


def argvs(base):
    p = pathlib.Path(base, "rnsfake-argv")
    return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


def fake_python(base, bindir):
    """<bindir>/python: records its argv, drops the leading -I (else the fake package could not be found) and runs the
    rest under this interpreter with the fake RNS first on the path."""
    base = pathlib.Path(base)
    for rel, text in PACKAGE.items():
        (base / "rnsfake-pkg" / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / "rnsfake-pkg" / rel).write_text(text)
    env = {"PYTHONPATH": f"{base / 'rnsfake-pkg'}:{HERE}", "RNSFAKE_MARKS": str(base / "rnsfake-marks")}
    bindir.mkdir(parents=True, exist_ok=True)
    py = bindir / "python"
    py.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                  f"open({str(base / 'rnsfake-argv')!r}, 'a').write(json.dumps(sys.argv) + '\\n')\n"
                  "a = sys.argv[1:]; a = a[1:] if a[:1] == ['-I'] else a\n"
                  f"os.environ.update({env!r})\nos.execv(sys.executable, [sys.executable, *a])\n")
    py.chmod(0o755)


def cli(base, bindir, name, kind, paths=(), ifaces=()):
    """<bindir>/<rnpath|rnstatus>: the pinned client as the base read ran it, per scenario. "none" / "bound": its own
    instance with the config's interfaces (rnpath in both; rnstatus only in "bound": it refuses with no instance at all)."""
    m = pathlib.Path(base, "rnsfake-marks")
    own = kind == "bound" or (kind == "none" and name == "rnpath")
    lines = [f"echo {OWN} >> '{m}'"] if own else []
    if kind == "delay":
        lines.append("exec sleep 3")                       # wallclock: the read's own timeout is under test
    elif kind == "hung":
        lines.append("exec sleep 30")                      # wallclock: a read that never answers
    elif name == "rnpath" and kind == "wrongkey":
        lines += [f"echo '{ln}'" for ln in RPC_FAILED.splitlines()]
    elif name == "rnpath" and kind == "up":
        lines += [f"echo '<{p}> is 1 hop away via <x> on LoRa r5'" for p in paths]
    elif name == "rnstatus" and kind in ("up", "unix", "bound"):
        lines.append(f"echo '{json.dumps({'interfaces': [{'name': n, 'status': s} for n, s in ifaces]})}'")
    elif name == "rnstatus" and kind == "none":
        lines.append("echo 'No shared RNS instance available to get status from'; exit 1")
    bindir.mkdir(parents=True, exist_ok=True)
    (bindir / name).write_text("#!/bin/sh\n" + "\n".join(lines) + "\n")
    (bindir / name).chmod(0o755)


class Rpc:
    """A shared instance's RPC for the config dir `cfg` (its config + transport identity written here). kind: up, none
    (nothing bound), bound (the port bound, not listening), acceptclose (accepts and closes), wrongkey, badreply (`reply`
    as the answer to every request; default None), hung (authenticates, never answers), delay (answers after 3 s), badport (a
    hex control port). family tcp or unix (\\0rns/<name>/rpc); rpckey: the config's rpc_key is the key; conf: the config's
    [interfaces] body. A listening kind binds its Listener itself (tcp: port 0, then its address), so no port is freed
    between finding it and listening on it."""
    def __init__(self, kind, cfg, family="tcp", rpckey=False, paths=(), ifaces=(), conf="  [[LoRa r2]]\n    enabled = yes",
                 reply=None):
        self.kind, self.cfg, self.paths, self.ifaces, self.calls = kind, pathlib.Path(cfg), list(paths), list(ifaces), []
        self.reply = reply
        self.stop, self.sock, self.lst, self.thread = threading.Event(), None, None, None
        (self.cfg / "storage").mkdir(parents=True, exist_ok=True)
        prv = os.urandom(64)
        (self.cfg / "storage" / "transport_identity").write_bytes(prv)
        key = os.urandom(32) if rpckey else hashlib.sha256(prv).digest()
        lines = ["[reticulum]", "  share_instance = Yes"]
        if rpckey:
            lines.append(f"  rpc_key = {key.hex()}")
        listen = kind in ("up", "wrongkey", "badreply", "hung", "delay")
        lkey = os.urandom(32) if kind == "wrongkey" else key
        if family == "unix":
            name = f"rnsfake-{os.getpid()}-{os.urandom(4).hex()}"
            lines.append(f"  instance_name = {name}")
            self.addr, self.fam = f"\0rns/{name}/rpc", "AF_UNIX"
            if listen:
                self.lst = mc.Listener(self.addr, family=self.fam, authkey=lkey)
            elif kind in ("bound", "acceptclose"):
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.bind(self.addr)                  # bound: held, never listening (every connect is refused)
        else:
            self.fam = "AF_INET"
            if listen:
                self.lst = mc.Listener(("127.0.0.1", 0), family=self.fam, authkey=lkey)
                self.addr = self.lst.address
            else:
                self.sock = socket.socket()
                self.sock.bind(("127.0.0.1", 0))
                self.addr = self.sock.getsockname()        # bound: held, never listening (every connect is refused)
                if kind not in ("bound", "acceptclose"):    # none (and badport): nothing bound
                    self.sock.close()
                    self.sock = None
            lines += ["  shared_instance_type = tcp", "  instance_control_port = " +
                      ("0xdeadbeef1234" if kind == "badport" else str(self.addr[1]))]
        (self.cfg / "config").write_text("\n".join([*lines, "[interfaces]", conf, ""]))
        if kind == "acceptclose":
            self.sock.listen()
            self.thread = threading.Thread(target=self._close_each, daemon=True)
        elif listen:
            self.thread = threading.Thread(target=self._serve, daemon=True)
        if self.thread:
            self.thread.start()

    def _close_each(self):
        while not self.stop.is_set():
            try:
                self.sock.accept()[0].close()
            except OSError:
                return

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn = self.lst.accept()
            except OSError:
                return
            except Exception:                              # a client with another key: refused, as the instance does
                continue
            with conn:
                try:
                    call = unpackb(conn.recv_bytes())
                    self.calls.append(call)
                    if self.kind == "hung":
                        self.stop.wait()                   # authenticated, never answered
                        continue
                    if self.kind == "delay":
                        self.stop.wait(3)                  # wallclock: the read's own timeout is under test
                    conn.send_bytes(packb(self._answer(call)))
                except (EOFError, OSError):
                    pass

    def _answer(self, call):
        if self.kind == "badreply":
            return self.reply
        if call.get("get") == "path_table":
            return [{"hash": bytes.fromhex(p)} for p in self.paths]
        return {"interfaces": [{"name": n, "status": s} for n, s in self.ifaces]}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop.set()
        if self.thread:                                    # wake a blocked accept, then close
            try:
                with socket.socket(socket.AF_UNIX if self.fam == "AF_UNIX" else socket.AF_INET) as w:
                    w.settimeout(1)
                    w.connect(self.addr)
            except OSError:
                pass
        for c in (self.lst, self.sock):
            if c is not None:
                c.close()
        if self.thread:
            self.thread.join(timeout=5)
