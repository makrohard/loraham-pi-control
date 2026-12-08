"""The Meshtastic node identity step (lhpc/data/scripts/meshtastic-set-owner.py) closes only after the node's replies.

Setting the owner makes the library ask the local node for an admin passkey; a client that closes before that
reply leaves it for the next client. The script waits for an admin packet and for the ack of its own set_owner packet
(the library's ack test: no errorReason, or "NONE"), and fails on a refusal or when a reply does not come.

The unit venv has neither the Meshtastic library nor pypubsub, so both are fakes in sys.modules with the real call
signatures: `pub.subscribe`/`pub.sendMessage` deliver a topic to the listeners of it and of its parent topics, and the
fake interface publishes on the library's topic names. When a packet arrives is set per case: during the connect,
inside setOwner (before it returns), or once the script starts its wait (the injected event publishes those first);
a script that never waits never sees them. The real library and node are exercised by the release checks.
After an acknowledged owner the script waits out the node's reboot on the API port's plain connections: `_run` hands
it a fake port (`_Api`: per connection the watch that the node closes, one it never closes, a refused connect, or an
accepted one) and the test's fake clock, so the 20 s / 30 s bounds cost no real time; `api=None` keeps the real
connections for the one test that serves the port itself.
"""

import importlib.util
import socket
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
BACK = "; node rebooted, API back after 0.0 s"       # the reboot wait's suffix under the fake clock


class _Api:
    """The API port as the script's plain connections meet it, one outcome per connection (the last one repeats):
    "eof" = connected, the node closes it (its reboot); "silent" = connected, nothing comes; "refused"; "accept"."""

    def __init__(self, log, outcomes, clock):
        self.log, self.outcomes, self.clock = log, list(outcomes), clock

    def create_connection(self, address, timeout=None):
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        self.log.append(("api", outcome))
        if outcome == "refused":
            raise ConnectionRefusedError(111, "Connection refused")
        return _Conn(outcome, self.clock)


class _Conn:
    def __init__(self, outcome, clock):
        self.outcome, self.clock, self.timeout = outcome, clock, None

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv(self, size):
        if self.outcome == "silent":                  # nothing comes: the watch's own bound runs out
            assert self.timeout is not None, "the watch waits without a bound"
            self.clock.advance(self.timeout)
            raise TimeoutError("timed out")
        return b""

    def close(self):
        pass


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


def _run(monkeypatch, capsys, clock, on_connect=(), in_set_owner=(), on_wait=(), api=("eof", "accept"),
         argv=ARGV):
    """Run the script's main with the fakes; returns (rc, captured stdout/stderr, log of packets / calls in order).
    `api`: the outcomes of the script's plain connections to the API port (see _Api), or None for real ones."""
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
    # raising=False: a script without the reboot wait runs its unchanged main (the red-before shows behaviour)
    monkeypatch.setattr(script, "monotonic", clock.monotonic, raising=False)
    monkeypatch.setattr(script, "sleep", clock.sleep, raising=False)
    if api is not None:
        monkeypatch.setattr(script, "create_connection", _Api(log, api, clock).create_connection, raising=False)
    rc = script.main(argv)
    return rc, capsys.readouterr(), log


def _close_after(log, *portnums):
    """Each named packet was delivered before close() (close is called exactly once)."""
    closes = [i for i, e in enumerate(log) if e == ("close",)]
    assert len(closes) == 1, log
    for portnum in portnums:
        assert any(e[0] == "packet" and e[2] == portnum for e in log[:closes[0]]), (portnum, log)


def test_owner_set_once_the_admin_reply_and_the_ack_came(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK])
    assert rc == 0
    assert cap.err.strip() == "owner set and acknowledged (admin packets before/after set_owner: 0/1)" + BACK
    assert log[:2] == [("connect", "127.0.0.1", 4403), ("setOwner", "Node One", "N1")]
    _close_after(log, "ADMIN_APP", "ROUTING_APP")


def test_an_ack_without_the_admin_reply_fails(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ACK])
    assert rc == 1
    assert "no admin reply" in cap.err and "no ack" not in cap.err
    assert log[-1] == ("close",)


def test_no_reply_at_all_fails(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock)
    assert rc == 1
    assert "no ack and no admin reply" in cap.err
    assert log[-1] == ("close",)


def test_an_admin_packet_queued_before_the_connect_counts(monkeypatch, capsys, fake_clock):
    # The library then holds the key and asks for none, so the ack is all that follows.
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_connect=[ADMIN], on_wait=[ACK])
    assert rc == 0
    assert cap.err.strip() == "owner set and acknowledged (admin packets before/after set_owner: 1/0)" + BACK
    _close_after(log, "ROUTING_APP")


def test_a_routing_reply_to_another_packet_is_not_the_ack(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, in_set_owner=[ADMIN, _routing(SENT_ID - 1)], on_wait=[ACK])
    assert (rc, cap.err.strip()) == (0, "owner set and acknowledged (admin packets before/after set_owner: 0/1)" + BACK)
    acks = [i for i, e in enumerate(log) if e == ("packet", "meshtastic.receive.routing", "ROUTING_APP")]
    assert len(acks) == 2 and acks[1] < log.index(("close",)), log


def test_a_refusal_of_set_owner_fails_and_names_the_reason(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, in_set_owner=[ADMIN, _routing(SENT_ID, "NO_CHANNEL")])
    assert rc == 1
    assert cap.err.strip() == "set_owner refused by the node: NO_CHANNEL"
    assert log[-1] == ("close",)


@pytest.mark.parametrize("routing", [{}, {"errorReason": "NONE"}])
def test_the_ack_is_the_librarys_ack(monkeypatch, capsys, fake_clock, routing):
    ack = ("meshtastic.receive.routing",
           {"from": 1, "decoded": {"portnum": "ROUTING_APP", "requestId": SENT_ID, "routing": routing}})
    rc, cap, _ = _run(monkeypatch, capsys, fake_clock, in_set_owner=[ADMIN, ack])
    assert (rc, cap.err.strip()) == (0, "owner set and acknowledged (admin packets before/after set_owner: 0/1)" + BACK)


def _serve_reboot(listener, seen):
    """The node as T1 meets it: accept the watch and close it (the reboot), keep listening, accept the back poll.
    Every accept is bounded, so a script that never connects fails the test instead of hanging it."""
    listener.settimeout(5)
    try:
        for what in ("watch", "back"):
            conn, _ = listener.accept()
            seen.append(what)
            conn.close()
    except OSError:
        pass


def test_the_step_returns_after_the_node_closed_the_watch_and_listens_again(monkeypatch, capsys, fake_clock):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        seen = []
        node = threading.Thread(target=_serve_reboot, args=(listener, seen), daemon=True)
        node.start()
        argv = [*ARGV[:1], f"127.0.0.1:{listener.getsockname()[1]}", *ARGV[2:]]
        rc, cap, _ = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK], api=None, argv=argv)
        node.join(10)
    assert rc == 0
    assert cap.err.strip() == "owner set and acknowledged (admin packets before/after set_owner: 0/1)" + BACK
    assert seen == ["watch", "back"]


def test_a_reboot_without_the_api_back_fails_the_step(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK], api=("eof", "refused"))
    assert rc == 1
    assert cap.err.strip() == ("owner set and acknowledged (admin packets before/after set_owner: 0/1); "
                               "node rebooted, API not back within 30 s")
    assert fake_clock.monotonic() >= 1030.0           # the 30 s bound ran out on the fake clock


def test_no_reboot_within_the_bound_passes_and_says_so(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK], api=("silent",))
    assert rc == 0
    assert cap.err.strip() == ("owner set and acknowledged (admin packets before/after set_owner: 0/1); "
                               "no reboot within 20 s")
    assert [e for e in log if e[0] == "api"] == [("api", "silent")]      # no back poll
    assert fake_clock.monotonic() == 1020.0           # the 20 s bound ran out on the fake clock


def test_the_watch_opens_only_after_the_interface_closed(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK])
    assert rc == 0
    calls = [e for e in log if e[0] != "packet"]
    assert calls == [("connect", "127.0.0.1", 4403), ("setOwner", "Node One", "N1"), ("close",),
                     ("api", "eof"), ("api", "accept")]


def test_a_failed_owner_verdict_does_not_wait(monkeypatch, capsys, fake_clock):
    # A guard: the step never waited before the reboot wait came, so its ability to fail is a wait on rc 1.
    rc, cap, log = _run(monkeypatch, capsys, fake_clock)
    assert rc == 1
    assert log[-1] == ("close",)
    assert not [e for e in log if e[0] == "api"]


def test_a_refused_watch_means_the_reboot_began(monkeypatch, capsys, fake_clock):
    rc, cap, log = _run(monkeypatch, capsys, fake_clock, on_wait=[ADMIN, ACK],
                        api=("refused", "refused", "accept"))
    assert rc == 0
    assert cap.err.strip() == ("owner set and acknowledged (admin packets before/after set_owner: 0/1); "
                               "node rebooted, API back after 0.2 s")
    assert [e for e in log if e[0] == "api"] == [("api", "refused"), ("api", "refused"), ("api", "accept")]
