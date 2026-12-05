"""The Meshtastic node identity step (lhpc/data/scripts/meshtastic-set-owner.py) closes only after the node's replies.

Setting the owner makes the library ask the local node for an admin passkey; a client that closes before that
reply leaves it for the next client. The script waits for an admin packet and for the ack of its own set_owner packet
(the library's ack test: no errorReason, or "NONE"), and fails on a refusal or when a reply does not come.

The unit venv has neither the Meshtastic library nor pypubsub, so both are fakes in sys.modules with the real call
signatures: `pub.subscribe`/`pub.sendMessage` deliver a topic to the listeners of it and of its parent topics, and the
fake interface publishes on the library's topic names. When a packet arrives is set per case: during the connect,
inside setOwner (before it returns), or once the script starts its wait (the injected event publishes those first);
a script that never waits never sees them. The real library and node are exercised by the release checks.
"""

import importlib.util
import sys
import threading
import types

import pytest
import repo_paths

_SCRIPT = repo_paths.REPO / "lhpc" / "data" / "scripts" / "meshtastic-set-owner.py"
SENT_ID = 4242
ARGV = ["--host", "127.0.0.1:4403", "--set-owner", "Node One", "--set-owner-short", "N1", "--timeout", "0"]

ADMIN = ("meshtastic.receive.admin", {"from": 1, "decoded": {"portnum": "ADMIN_APP", "admin": {}}})


def _routing(request_id, reason=None):
    routing = {} if reason is None else {"errorReason": reason}
    return ("meshtastic.receive.routing",
            {"from": 1, "decoded": {"portnum": "ROUTING_APP", "requestId": request_id, "routing": routing}})


ACK = _routing(SENT_ID)


class _Pub:
    def __init__(self, log):
        self.listeners, self.log = [], log

    def subscribe(self, listener, topicName):
        self.listeners.append((topicName, listener))

    def sendMessage(self, topicName, **msgData):
        self.log.append(("packet", topicName, msgData["packet"]["decoded"]["portnum"]))
        for topic, listener in list(self.listeners):
            if topicName == topic or topicName.startswith(topic + "."):
                listener(**msgData)


def _run(monkeypatch, capsys, on_connect=(), in_set_owner=(), on_wait=()):
    """Run the script's main with the fakes; returns (rc, captured stdout/stderr, log of packets / calls in order)."""
    log = []
    pub = _Pub(log)

    def publish(packets, iface):
        for topic, packet in packets:
            pub.sendMessage(topic, packet=packet, interface=iface)

    class Node:
        def __init__(self, iface):
            self.iface = iface

        def setOwner(self, long_name=None, short_name=None, is_licensed=False, is_unmessagable=None):
            log.append(("setOwner", long_name, short_name))
            publish(in_set_owner, self.iface)
            return types.SimpleNamespace(id=SENT_ID)

    class TCPInterface:
        def __init__(self, hostname, debugOut=None, noProto=False, connectNow=True, portNumber=4403,
                     noNodes=False, timeout=300):
            log.append(("connect", hostname, portNumber))
            self.localNode = Node(self)
            publish(on_connect, self)

        def close(self):
            log.append(("close",))

    class WaitEvent(threading.Event):
        def wait(self, timeout=None):
            if not self.is_set():
                publish(on_wait, None)
            return super().wait(timeout)

    meshtastic = types.ModuleType("meshtastic")
    tcp = types.ModuleType("meshtastic.tcp_interface")
    tcp.TCPInterface = TCPInterface
    pubsub = types.ModuleType("pubsub")
    pubsub.pub = pub
    monkeypatch.setitem(sys.modules, "meshtastic", meshtastic)
    monkeypatch.setitem(sys.modules, "meshtastic.tcp_interface", tcp)
    monkeypatch.setitem(sys.modules, "pubsub", pubsub)
    spec = importlib.util.spec_from_file_location("meshtastic_set_owner", _SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "Event", WaitEvent)
    rc = script.main(ARGV)
    return rc, capsys.readouterr(), log


def _close_after(log, *portnums):
    """Each named packet was delivered before close() (close is called exactly once)."""
    closes = [i for i, e in enumerate(log) if e == ("close",)]
    assert len(closes) == 1, log
    for portnum in portnums:
        assert any(e[0] == "packet" and e[2] == portnum for e in log[:closes[0]]), (portnum, log)


def test_owner_set_once_the_admin_reply_and_the_ack_came(monkeypatch, capsys):
    rc, cap, log = _run(monkeypatch, capsys, on_wait=[ADMIN, ACK])
    assert rc == 0
    assert cap.err.strip() == "owner set and acknowledged (admin packets before/after set_owner: 0/1)"
    assert log[:2] == [("connect", "127.0.0.1", 4403), ("setOwner", "Node One", "N1")]
    _close_after(log, "ADMIN_APP", "ROUTING_APP")


def test_an_ack_without_the_admin_reply_fails(monkeypatch, capsys):
    rc, cap, log = _run(monkeypatch, capsys, on_wait=[ACK])
    assert rc == 1
    assert "no admin reply" in cap.err and "no ack" not in cap.err
    assert log[-1] == ("close",)


def test_no_reply_at_all_fails(monkeypatch, capsys):
    rc, cap, log = _run(monkeypatch, capsys)
    assert rc == 1
    assert "no ack and no admin reply" in cap.err
    assert log[-1] == ("close",)


def test_an_admin_packet_queued_before_the_connect_counts(monkeypatch, capsys):
    # The library then holds the key and asks for none, so the ack is all that follows.
    rc, cap, log = _run(monkeypatch, capsys, on_connect=[ADMIN], on_wait=[ACK])
    assert rc == 0
    assert cap.err.strip() == "owner set and acknowledged (admin packets before/after set_owner: 1/0)"
    _close_after(log, "ROUTING_APP")


def test_a_routing_reply_to_another_packet_is_not_the_ack(monkeypatch, capsys):
    rc, cap, log = _run(monkeypatch, capsys, in_set_owner=[ADMIN, _routing(SENT_ID - 1)], on_wait=[ACK])
    assert (rc, cap.err.strip()) == (0, "owner set and acknowledged (admin packets before/after set_owner: 0/1)")
    acks = [i for i, e in enumerate(log) if e == ("packet", "meshtastic.receive.routing", "ROUTING_APP")]
    assert len(acks) == 2 and acks[1] < log.index(("close",)), log


def test_a_refusal_of_set_owner_fails_and_names_the_reason(monkeypatch, capsys):
    rc, cap, log = _run(monkeypatch, capsys, in_set_owner=[ADMIN, _routing(SENT_ID, "NO_CHANNEL")])
    assert rc == 1
    assert cap.err.strip() == "set_owner refused by the node: NO_CHANNEL"
    assert log[-1] == ("close",)


@pytest.mark.parametrize("routing", [{}, {"errorReason": "NONE"}])
def test_the_ack_is_the_librarys_ack(monkeypatch, capsys, routing):
    ack = ("meshtastic.receive.routing",
           {"from": 1, "decoded": {"portnum": "ROUTING_APP", "requestId": SENT_ID, "routing": routing}})
    rc, cap, _ = _run(monkeypatch, capsys, in_set_owner=[ADMIN, ack])
    assert (rc, cap.err.strip()) == (0, "owner set and acknowledged (admin packets before/after set_owner: 0/1)")
