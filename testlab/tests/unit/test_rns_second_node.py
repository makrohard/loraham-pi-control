"""The release lane's second Reticulum node: the helper (lhpc_testlab/data/rns-second-node.py), the context manager
that holds it for a body (`lhpc_testlab.release.second_node_announcing`) and what the lane then reads in MeshChat's
interface and path lists.

This venv has no RNS, so the helper runs against a fake package here; against the pinned Reticulum it runs in the
release lane (test_release_reticulum)."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from lhpc_testlab import data_path, release

from lhpc.core.assets import asset_path

_HELPER = data_path("rns-second-node.py")
_HASH = "ab" * 16

_FAKE_RNS = f'''
import os

LOG_ERROR = 1


class _Interface:
    online = True


class Transport:
    interfaces = [_Interface()]


class Reticulum:
    def __init__(self, configdir=None, loglevel=None):
        if os.environ.get("FAKE_RNS_FAILS"):
            raise OSError("no such host")


class Identity:
    pass


class Destination:
    IN, SINGLE = 17, 0
    hash = bytes.fromhex("{_HASH}")

    def __init__(self, identity, direction, type, app_name, *aspects):
        pass

    def announce(self):
        print("[Error] a line of RNS's own log on stdout")
'''

# The helper's two answers to the lane, as real processes.
_ANNOUNCES = f'''
import pathlib, sys
print("[Error] a line of RNS's own log")
print("announcing {_HASH}", flush=True)
sys.stdin.read()
pathlib.Path(sys.argv[1], "released").write_text(" ".join(sys.argv[2:]))
'''
_CANNOT = '''
import sys
print("not connected: ConnectionError: 127.0.0.1:4242 did not accept a connection", file=sys.stderr)
sys.exit(2)
'''
# Busy with its proof of work: a worker holds its output open, and closing its stdin does not end it.
_WORKS = f'''
import subprocess, sys
worker = subprocess.Popen([sys.executable, "-c", "import pathlib, sys, time; "
                           "time.sleep(10); "  # wallclock: a worker that outlives the 2 s bound
                           "pathlib.Path(sys.argv[1], 'work-ended').touch()", sys.argv[1]])
print("announcing {_HASH}", flush=True)
worker.wait()
'''


def _run_helper(tmp_path, **env):
    (tmp_path / "RNS.py").write_text(_FAKE_RNS)
    return subprocess.run([sys.executable, str(_HELPER), str(tmp_path / "conf"), "127.0.0.1", "4242"], input="",
                          capture_output=True, text=True, timeout=60, check=False,
                          env={**os.environ, "PYTHONPATH": str(tmp_path), **env})


def test_it_announces_from_a_config_that_shares_nothing_and_has_only_the_link_to_the_node(tmp_path):
    res = _run_helper(tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stdout.splitlines()[-1] == f"announcing {_HASH}"
    lines = [line.strip() for line in (tmp_path / "conf" / "config").read_text().splitlines()]
    assert "share_instance = No" in lines
    assert [line for line in lines if line.startswith("type")] == ["type = TCPClientInterface"]
    assert {"target_host = 127.0.0.1", "target_port = 4242"} <= set(lines)


def test_a_node_that_does_not_start_announces_nothing_and_exits_2(tmp_path):
    res = _run_helper(tmp_path, FAKE_RNS_FAILS="1")
    assert (res.returncode, res.stdout, res.stderr) == (2, "", "not connected: OSError: no such host\n")


def _lane_helper(monkeypatch, tmp_path, text, **bound):
    script = tmp_path / "helper.py"
    script.write_text(text)
    monkeypatch.setattr(release, "data_path", lambda name: script)
    return release.second_node_announcing(sys.executable, tmp_path, 4242, **bound)


def test_the_lane_gets_the_hash_and_the_node_stays_for_the_body(monkeypatch, tmp_path):
    with _lane_helper(monkeypatch, tmp_path, _ANNOUNCES) as peer:
        assert peer == _HASH
        assert not (tmp_path / "released").exists()
    assert (tmp_path / "released").read_text() == "127.0.0.1 4242"


def test_a_second_node_that_cannot_connect_fails_the_case_and_the_body_never_runs(monkeypatch, tmp_path):
    ran = []
    with pytest.raises(AssertionError) as caught, _lane_helper(monkeypatch, tmp_path, _CANNOT):
        ran.append(True)
    assert "the second node did not connect to the node (rc 2): not connected:" in str(caught.value)
    assert ran == []


@pytest.mark.slow
@pytest.mark.wallclock("the bound under test is real time: 2 s on a real helper and its worker")
def test_the_timeout_ends_a_second_node_at_work_together_with_its_workers(monkeypatch, tmp_path):
    with pytest.raises(RuntimeError, match="the body fails during the work"), \
            _lane_helper(monkeypatch, tmp_path, _WORKS, timeout=2):
        raise RuntimeError("the body fails during the work")
    assert not (tmp_path / "work-ended").exists()     # the block did not wait for the worker


def test_the_lane_dials_the_client_access_port_lhpc_renders():
    client_access = asset_path("bases/reticulum.conf").read_text().split("[[Client access]]", 1)[1].split("[[", 1)[0]
    assert f"listen_port = {release.RNS_CLIENT_ACCESS}" in [line.strip() for line in client_access.splitlines()]


def test_meshchats_lists_count_only_with_a_tunnel_and_the_announced_path():
    # reticulum-meshchat@3f259bb meshchat.py:1737-1784
    lora, peer = {"name": "LoRa", "tunnel_id": None}, {"name": "Client access", "tunnel_id": "ef" * 32}
    assert release.meshchat_lists_a_tunnel({"interface_stats": {"interfaces": [lora, peer]}})
    assert not release.meshchat_lists_a_tunnel({"interface_stats": {"interfaces": [lora]}})
    assert not release.meshchat_lists_a_tunnel({"interface_stats": {"interfaces": [{**peer, "tunnel_id": "no tunnel"}]}})
    known = release.meshchat_lists_a_path_to(_HASH)
    assert known({"path_table": [{"hash": "cd" * 16}, {"hash": _HASH}]})
    assert not known({"path_table": [{"hash": "cd" * 16}]})
    assert not known({"path_table": []})
