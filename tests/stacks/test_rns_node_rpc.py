"""The Reticulum node's RPC client (lhpc/data/scripts/rns-node-rpc.py): one authenticated request to the node's
shared instance, the way RNS's own client asks it, and never an instance of its own.

The script runs as its own process, as LHPC runs it, against a real `multiprocessing.connection` listener on loopback
(a TCP port from the OS, or a Linux abstract socket with a per-test name) that answers one request. RNS itself is a fake
package on PYTHONPATH (the unit venv has no RNS): its identity file reader, its full hash and the message pack pair the
listener uses too. So the script runs WITHOUT `-I` here (under `-I` PYTHONPATH is not on sys.path); production's argv
(the node's venv python, `-I`) is asserted in tests/core/test_reticulum_members.py, and the wire against the pinned RNS
is checked in CI (.github/scripts/check-node-rpc.py).
"""

import hashlib
import json
import multiprocessing.connection as mc
import socket
import subprocess
import sys
import textwrap
import threading
import uuid

import pytest

import repo_paths

_SCRIPT = repo_paths.REPO / "lhpc" / "data" / "scripts" / "rns-node-rpc.py"
_IDENTITY = b"transport identity private key bytes"
_KEY = hashlib.sha256(_IDENTITY).digest()                   # the fake's full hash of the transport identity's key
_STATS = {"interfaces": [{"name": "LoRaSPIInterface[LoRa r1]", "status": True, "rxb": 12},
                         {"name": "AutoInterface[Default Interface]", "status": False, "rxb": 0}], "rxb": 12}

_FAKE_RNS = {
    "RNS/__init__.py": '''
        import hashlib

        LOG_NONE, loglevel = -1, 4

        def log(msg):                            # as RNS: to stdout unless the log level is LOG_NONE
            if loglevel != LOG_NONE:
                print(msg)

        class _Identity:
            def __init__(self, key):
                self._key = key

            def get_private_key(self):
                return self._key

        class Identity:
            @staticmethod
            def full_hash(data):
                return hashlib.sha256(data).digest()

            @staticmethod
            def from_file(path):                 # as RNS: the identity, or None when the file cannot be loaded
                try:
                    with open(path, "rb") as f:
                        return _Identity(f.read())
                except OSError as e:
                    log(f"Error while loading identity from {path}: {e}")
                    return None
        ''',
    "RNS/vendor/__init__.py": "",
    "RNS/vendor/umsgpack.py": '''
        import json

        def packb(obj):
            return json.dumps(obj).encode()

        def unpackb(data):
            return json.loads(data)
        ''',
    "RNS/vendor/configobj.py": '''
        class ConfigObj(dict):                   # the [section] key = value subset a Reticulum config uses
            def __init__(self, path):
                super().__init__()
                section = None
                with open(path) as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("[") and not line.startswith("[["):
                            section = self.setdefault(line.strip("[]"), {})
                        elif "=" in line and section is not None:
                            key, value = (part.strip() for part in line.split("=", 1))
                            section[key] = value
        ''',
}


def _pack(obj):
    return json.dumps(obj).encode()


@pytest.fixture
def fake_rns(tmp_path):
    root = tmp_path / "fake-rns"
    for rel, text in _FAKE_RNS.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    return root


def _config(tmp_path, reticulum: dict, identity: bool = True):
    conf = tmp_path / "node"
    (conf / "storage").mkdir(parents=True)
    lines = ["[reticulum]", *(f"  {k} = {v}" for k, v in reticulum.items()), "", "[interfaces]", ""]
    (conf / "config").write_text("\n".join(lines))
    if identity:
        (conf / "storage" / "transport_identity").write_bytes(_IDENTITY)
    (conf / "storage" / "identity").write_bytes(b"another identity")   # never the key (only transport_identity is)
    return conf


class _Node:
    """A listener that answers one request, as the node's RPC thread does; what it saw is recorded."""

    def __init__(self, address, family, key, answer):
        self.listener = mc.Listener(address, family=family, authkey=key)
        self.address, self.family, self.key, self.answer = self.listener.address, family, key, answer
        self.asked, self.errors = [], []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            with self.listener.accept() as conn:
                self.asked.append(json.loads(conn.recv_bytes()))
                conn.send_bytes(_pack(self.answer))
        except (mc.AuthenticationError, EOFError, OSError) as e:      # recorded, the test decides (C8)
            self.errors.append(type(e).__name__)

    def close(self):
        if self.thread.is_alive():                   # the script never connected: release the accept
            try:
                mc.Client(self.address, family=self.family, authkey=self.key).close()
            except OSError:
                pass
        self.thread.join(10)
        self.listener.close()
        assert not self.thread.is_alive()


@pytest.fixture
def node():
    started = []

    def start(address=("127.0.0.1", 0), family="AF_INET", key=_KEY, answer=None):
        started.append(_Node(address, family, key, answer))
        return started[-1]
    yield start
    for n in started:
        n.close()


def _tcp(n, **extra):
    return {"shared_instance_type": "tcp", "instance_control_port": n.address[1], **extra}


def _marker(res):
    """The first field of the script's one stderr line ("no answer", "usage")."""
    return res.stderr.split(":", 1)[0]


def _run(fake_rns, conf, *args):
    return subprocess.run([sys.executable, str(_SCRIPT), str(conf), *args], capture_output=True, text=True,
                          timeout=30, env={"PYTHONPATH": str(fake_rns), "PATH": "/usr/bin:/bin"})


def test_the_interface_list_comes_from_the_tcp_control_port_with_the_transport_identitys_key(tmp_path, fake_rns, node):
    n = node(answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n, shared_instance_port=1)), "interface_stats")
    assert (res.returncode, res.stderr) == (0, "")
    assert json.loads(res.stdout) == {"interfaces": [{"name": "LoRaSPIInterface[LoRa r1]", "status": True},
                                                     {"name": "AutoInterface[Default Interface]", "status": False}]}
    assert n.asked == [{"get": "interface_stats"}] and n.errors == []


def test_without_tcp_the_node_is_asked_on_its_abstract_socket(tmp_path, fake_rns, node):
    name = f"lhpc-test-{uuid.uuid4().hex}"
    n = node(address=f"\0rns/{name}/rpc", family="AF_UNIX", answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, {"instance_name": name}), "interface_stats")
    assert res.returncode == 0 and n.asked == [{"get": "interface_stats"}], res.stderr


@pytest.mark.parametrize("call, verb", [("attach_interface", "attached"), ("detach_interface", "detached"),
                                        ("reload_interface", "reloaded")])
@pytest.mark.parametrize("answer, rc, line", [(True, 0, "Interface LoRa r1 was {verb}"),
                                              (False, 1, "Could not {stem} interface LoRa r1"),
                                              (None, 1, "The interface LoRa r1 does not exist")])
def test_a_change_is_one_manage_request_and_the_exit_follows_the_answer(tmp_path, fake_rns, node, call, verb, answer,
                                                                         rc, line):
    n = node(answer=answer)
    res = _run(fake_rns, _config(tmp_path, _tcp(n)), call, "LoRa r1")
    assert (res.returncode, res.stdout) == (rc, line.format(verb=verb, stem=call.split("_")[0]) + "\n"), res.stderr
    assert n.asked == [{"manage": call, "name": "LoRa r1"}]


def test_a_wrong_key_is_no_answer(tmp_path, fake_rns, node):
    n = node(key=hashlib.sha256(b"another node").digest(), answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n)), "interface_stats")
    assert (res.returncode, res.stdout) == (2, "") and _marker(res) == "no answer"
    assert n.asked == [] and n.errors == ["AuthenticationError"]


def test_a_port_taken_but_refusing_connections_is_no_answer(tmp_path, fake_rns):
    with socket.socket() as held:                     # bound, never listening: connect is refused
        held.bind(("127.0.0.1", 0))
        conf = _config(tmp_path, {"shared_instance_type": "tcp", "instance_control_port": held.getsockname()[1]})
        res = _run(fake_rns, conf, "interface_stats")
    assert (res.returncode, res.stdout) == (2, "") and res.stderr.split(": ")[:2] == ["no answer", "ConnectionRefusedError"]


@pytest.mark.parametrize("answer", [{}, [], {"interfaces": "LoRa r1"}, {"interfaces": ["LoRa r1"]},
                                    {"interfaces": [{"name": "LoRa r1", "status": "up"}]},
                                    {"interfaces": [{"name": 1, "status": True}]},
                                    {"interfaces": [{"status": True}]}])
def test_an_interface_list_not_of_the_pins_shape_is_no_answer(tmp_path, fake_rns, node, answer):
    n = node(answer=answer)
    res = _run(fake_rns, _config(tmp_path, _tcp(n)), "interface_stats")
    assert (res.returncode, res.stdout) == (2, "") and _marker(res) == "no answer", res.stderr


def test_a_change_answered_with_anything_but_a_bool_or_none_is_no_answer(tmp_path, fake_rns, node):
    n = node(answer="yes")
    res = _run(fake_rns, _config(tmp_path, _tcp(n)), "attach_interface", "LoRa r1")
    assert (res.returncode, res.stdout) == (2, "") and _marker(res) == "no answer"


def test_a_valid_rpc_key_in_the_config_is_the_key(tmp_path, fake_rns, node):
    key = bytes(range(32))
    n = node(key=key, answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n, rpc_key=key.hex())), "interface_stats")
    assert res.returncode == 0 and n.asked == [{"get": "interface_stats"}], res.stderr


def test_an_invalid_rpc_key_falls_back_to_the_transport_identitys_key_as_rns_does(tmp_path, fake_rns, node):
    n = node(answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n, rpc_key="not-hex")), "interface_stats")
    assert res.returncode == 0 and n.asked == [{"get": "interface_stats"}], res.stderr


def test_no_transport_identity_and_no_rpc_key_is_no_answer(tmp_path, fake_rns, node):
    n = node(answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n), identity=False), "interface_stats")
    assert (res.returncode, res.stdout) == (2, "") and _marker(res) == "no answer"
    assert n.asked == []


@pytest.mark.parametrize("args", [(), ("interface_stats", "LoRa r1"), ("attach_interface",), ("drop_path", "x")])
def test_an_unknown_call_is_refused_before_asking(tmp_path, fake_rns, node, args):
    n = node(answer=_STATS)
    res = _run(fake_rns, _config(tmp_path, _tcp(n)), *args)
    assert (res.returncode, res.stdout) == (2, "") and _marker(res) == "usage"
    assert n.asked == []
