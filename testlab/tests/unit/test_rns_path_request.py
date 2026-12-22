"""The release lane's path request through the running Reticulum node: the lab's one client
(lhpc_testlab/data/rns-path-request.py) and the lane's context manager around it
(`lhpc_testlab.release.path_request_through_node`).

The client runs as its own process. RNS is a fake package on PYTHONPATH (this venv has no RNS): its Reticulum records
how it was constructed and the client config it was given, its Transport records each path request; so the client runs
WITHOUT `-I` here (under `-I` PYTHONPATH is not on sys.path); the context manager's argv (`-I`) is asserted below, and
the client against the pinned RNS (attached, the request leaving the node, nothing brought up when the node's port is
free or held) is checked in CI (.github/scripts/check-node-rpc.py).
"""

import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import types

import pytest
from lhpc_testlab import data_path, release

from lhpc.core.assets import asset_path

_CLIENT = data_path("rns-path-request.py")
_NODE_RPC = asset_path("scripts/rns-node-rpc.py")      # the real product client: its key derivation is the client's
_IDENTITY = b"transport identity private key bytes"
_KEY = hashlib.sha256(_IDENTITY).hexdigest()           # the fake's full hash of the transport identity's key
_DEST = "ab" * 16
_SENT = "path request sent through the node"

_FAKE_RNS = {
    "RNS/__init__.py": '''
        import hashlib
        import json
        import os

        LOG_NONE, LOG_ERROR, loglevel = -1, 1, 4

        def _record(**event):
            with open(os.environ["FAKE_RNS_RECORD"], "a") as f:
                f.write(json.dumps(event) + "\\n")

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
                except OSError:
                    return None

        class Reticulum:                         # the pinned signature (RNS 1.6.2 Reticulum.py :240-242)
            def __init__(self, configdir=None, loglevel=None, logdest=None, verbosity=None,
                         require_shared_instance=False, shared_instance_type=None,
                         enable_stamping=False, enforce_stamps=False):
                path = os.path.join(configdir, "config")
                with open(path) as f:
                    text = f.read()
                _record(event="reticulum", require_shared_instance=require_shared_instance,
                        config=text, mode=oct(os.stat(path).st_mode & 0o777))
                state = os.environ["FAKE_RNS_STATE"]
                if state == "free":              # as RNS with require_shared_instance and nothing on the port
                    raise SystemError("No shared instance available, but application that started Reticulum "
                                      "required it")
                print("[Error] a line of RNS's own log on stdout")
                self.is_connected_to_shared_instance = state == "up"

        class Transport:
            @staticmethod
            def request_path(destination_hash):
                _record(event="request_path", destination=destination_hash.hex())
        ''',
    "RNS/vendor/__init__.py": "",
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


@pytest.fixture
def fake_rns(tmp_path):
    root = tmp_path / "fake-rns"
    for rel, text in _FAKE_RNS.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(textwrap.dedent(text))
    return root


def _node(tmp_path, reticulum: dict, interfaces: str = ""):
    conf = tmp_path / "node"
    (conf / "storage").mkdir(parents=True)
    lines = ["[reticulum]", *(f"  {k} = {v}" for k, v in reticulum.items()), "", "[interfaces]", interfaces]
    (conf / "config").write_text("\n".join(lines))
    (conf / "storage" / "transport_identity").write_bytes(_IDENTITY)
    return conf


def _env(fake_rns, tmp_path, state):
    return {**os.environ, "PYTHONPATH": str(fake_rns), "FAKE_RNS_STATE": state,
            "FAKE_RNS_RECORD": str(tmp_path / "record.jsonl")}


def _run(fake_rns, tmp_path, conf, state):
    res = subprocess.run([sys.executable, str(_CLIENT), str(conf), str(_NODE_RPC), str(tmp_path / "client"), _DEST],
                         input="", capture_output=True, text=True, timeout=60,
                         env=_env(fake_rns, tmp_path, state), check=False)
    rec = tmp_path / "record.jsonl"
    events = [json.loads(line) for line in rec.read_text().splitlines()] if rec.exists() else []
    return res, events


TCP_NODE = {"enable_transport": "No", "share_instance": "Yes", "shared_instance_type": "tcp",
            "shared_instance_port": "4242", "instance_control_port": "4243"}


def _client_config(*fields):
    return "\n".join(["[reticulum]", *(f"  {k} = {v}" for k, v in fields), f"  rpc_key = {_KEY}", "[interfaces]", ""])


def test_attached_it_sends_one_request_through_the_node_from_a_config_with_no_interface(fake_rns, tmp_path):
    res, events = _run(fake_rns, tmp_path, _node(tmp_path, TCP_NODE), "up")
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[-1] == _SENT
    init, request = events
    assert init["require_shared_instance"] is True
    assert init["mode"] == "0o600"                      # it carries the node's RPC key
    assert init["config"] == _client_config(("shared_instance_type", "tcp"), ("shared_instance_port", "4242"),
                                            ("instance_control_port", "4243"))
    assert request == {"event": "request_path", "destination": _DEST}


@pytest.mark.parametrize("state, why", [("held", "ConnectionError: the node's shared instance port refuses "
                                                  "connections"),
                                        ("free", "SystemError: No shared instance available, but application that "
                                                 "started Reticulum required it")])
def test_not_attached_it_sends_nothing_and_exits_2(fake_rns, tmp_path, state, why):
    res, events = _run(fake_rns, tmp_path, _node(tmp_path, TCP_NODE), state)
    assert res.returncode == 2
    assert res.stderr == f"not attached: {why}\n"
    assert _SENT not in res.stdout
    assert [e["event"] for e in events] == ["reticulum"]            # constructed (the anchor), no request


def test_a_valid_rpc_key_of_the_node_is_the_key(fake_rns, tmp_path):
    key = "cd" * 32
    res, events = _run(fake_rns, tmp_path, _node(tmp_path, {**TCP_NODE, "rpc_key": key}), "up")
    assert res.returncode == 0, res.stderr
    assert f"  rpc_key = {key}\n" in events[0]["config"]


def test_only_the_instance_fields_the_node_sets_are_written(fake_rns, tmp_path):
    res, events = _run(fake_rns, tmp_path, _node(tmp_path, {"instance_name": "lab1"}), "up")
    assert res.returncode == 0, res.stderr
    assert events[0]["config"] == _client_config(("instance_name", "lab1"))   # RNS's defaults stay the node's


def test_the_nodes_interfaces_never_reach_the_client_config(fake_rns, tmp_path):
    radios = textwrap.dedent("""\
          [[LoRa r1]]
            type = LoRaDaemonInterface
            enabled = yes
          [[LoRa r2]]
            type = LoRaDaemonInterface
            enabled = yes
        """)
    res, events = _run(fake_rns, tmp_path, _node(tmp_path, TCP_NODE, radios), "up")
    assert res.returncode == 0, res.stderr
    assert "LoRa r1" in (tmp_path / "node" / "config").read_text()  # anchor: the node has them
    assert events[0]["config"].endswith("[interfaces]\n")
    assert "[[" not in events[0]["config"]


@pytest.mark.slow
@pytest.mark.wallclock("a still-attached client is measured as not exiting within 1 s")
def test_it_stays_attached_until_its_stdin_closes(fake_rns, tmp_path):
    # One-sided: the client must not exit while its stdin is open (RNS sends its frame from its own I/O loop; whether
    # a client that exits at once still delivers it depends on the timing of RNS's exit RPC). A correct client never
    # exits here, so the window cannot fail it; one that exits right after its line does so within milliseconds.
    proc = subprocess.Popen([sys.executable, str(_CLIENT), str(_node(tmp_path, TCP_NODE)), str(_NODE_RPC),
                             str(tmp_path / "client"), _DEST], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=_env(fake_rns, tmp_path, "up"))
    watchdog = threading.Timer(60, proc.kill)      # bounds the marker read: a client that never prints it is killed
    watchdog.start()
    try:
        assert any(line.rstrip("\n") == _SENT for line in proc.stdout)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        _out, err = proc.communicate(timeout=60)
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, err
    events = [json.loads(line) for line in (tmp_path / "record.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["reticulum", "request_path"]


# --- the lane's context manager ---------------------------------------------------------------------------------


class _Proc:
    """A stand-in for the client process: its stdout lines, its exit status and stderr, what was done to it."""

    pid = 4242

    def __init__(self, argv, lines, rc, stderr, log):
        self.argv, self.stdout, self._rc, self._stderr, self.log = argv, io.StringIO("".join(lines)), rc, stderr, log
        self.returncode = None

    def communicate(self):
        self.log.append("communicate")
        self.returncode = self._rc
        return "", self._stderr


_KILLS_THE_GROUP = ("timer", 60.0, os.killpg, (_Proc.pid, signal.SIGKILL))


class _Timer:
    def __init__(self, log, interval, function, args):
        self.log = log
        log.append(("timer", interval, function, args))

    def start(self):
        self.log.append("start")

    def cancel(self):
        self.log.append("cancel")


@pytest.fixture
def lane(monkeypatch):
    """Patches the module's subprocess and threading with stand-ins; returns (set the client's run, the log)."""
    log, procs, run = [], [], {}

    def popen(argv, **kwargs):
        log.append(("popen", kwargs["stdin"], kwargs["stdout"], kwargs["stderr"], kwargs["start_new_session"]))
        procs.append(_Proc(argv, run["lines"], run["rc"], run.get("stderr", ""), log))
        return procs[-1]
    monkeypatch.setattr(release, "subprocess", types.SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE))
    monkeypatch.setattr(release, "threading", types.SimpleNamespace(Timer=lambda *a: _Timer(log, *a)))
    return run.update, log, procs


def test_the_client_runs_under_the_nodes_python_isolated(lane, tmp_path):
    setrun, _log, procs = lane
    setrun(lines=[_SENT + "\n"], rc=0)
    with release.path_request_through_node(tmp_path / "py", tmp_path / "node", tmp_path / "client"):
        pass
    argv = procs[0].argv
    assert argv[:-1] == [str(tmp_path / "py"), "-I", str(_CLIENT), str(tmp_path / "node"), str(_NODE_RPC),
                         str(tmp_path / "client")]
    assert re.fullmatch(r"[0-9a-f]{32}", argv[-1])


def test_attached_the_body_runs_then_the_client_is_released(lane, tmp_path):
    setrun, log, _procs = lane
    setrun(lines=["[Error] a line of RNS's own log\n", _SENT + "\n"], rc=0)
    with release.path_request_through_node(tmp_path / "py", tmp_path / "node", tmp_path / "client"):
        log.append("body")
    assert log == [("popen", subprocess.PIPE, subprocess.PIPE, subprocess.PIPE, True), _KILLS_THE_GROUP,
                   "start", "body", "communicate", "cancel"]


def _through_node(tmp_path):
    return release.path_request_through_node(tmp_path / "py", tmp_path / "node", tmp_path / "client")


def test_not_attached_the_body_never_runs_and_the_failure_names_the_client(lane, tmp_path):
    setrun, log, _procs = lane
    setrun(lines=["[Error] Local shared instance appears to be running, but it could not be connected\n"], rc=2,
           stderr="not attached: ConnectionError: the node's shared instance port refuses connections\n")
    with pytest.raises(AssertionError) as caught, _through_node(tmp_path):
        log.append("body")
    assert "the path request did not go through the node (rc 2): not attached: ConnectionError" in str(caught.value)
    assert log[1:] == [_KILLS_THE_GROUP, "start", "communicate", "cancel"]


def test_a_client_failing_after_a_completed_body_fails_the_case(lane, tmp_path):
    setrun, log, _procs = lane
    setrun(lines=[_SENT + "\n"], rc=1, stderr="Traceback ...\n")
    with pytest.raises(AssertionError, match=r"did not go through the node \(rc 1\): Traceback"), _through_node(tmp_path):
        log.append("body")
    assert log[-3:] == ["body", "communicate", "cancel"]


def test_a_failing_body_propagates_as_itself(lane, tmp_path):
    setrun, log, _procs = lane
    setrun(lines=[_SENT + "\n"], rc=1)
    with pytest.raises(ValueError, match="the TX wait failed"), _through_node(tmp_path):
        raise ValueError("the TX wait failed")
    assert log[-2:] == ["communicate", "cancel"]
