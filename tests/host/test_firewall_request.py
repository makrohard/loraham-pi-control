"""One automatic firewall apply, asked for over the request socket (`firewall_helper.op_request`).

The helper gets one request from a real connected socket and applies it with the same code as the sudo
command. Proven here is what it refuses on top: who may ask, the form and the time of a request, a first
apply, rules somebody else changed, and the SSH rule (on an SSH port an automatic change never lets in less
than the live rules do). The kernel's table is simulated; the helper's own read-back decides.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import socket
import struct

import pytest

from firewall_fixture import _candidate, _ep, nft_table
from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh

pytestmark = pytest.mark.safety("firewall-fail-closed")

REFUSED = fh.EXIT_CANDIDATE
HOME, LAN = "192.168.178.0/24", "10.0.0.0/8"


def _row(cidr, port=22, end=None, addr="*", proto="tcp"):
    return {"proto": proto, "family": "ipv6" if ":" in cidr else "ipv4", "addr": addr, "port": port,
            "port_end": end or port, "cidr": cidr}


def _page(port, cidrs=(), family="ipv4"):
    return {"proto": "tcp", "family": family, "addr": "*", "port": port, "allow_cidrs": list(cidrs)}


def _stack(port, **over):
    return _ep(id=f"kiss.tnc.tcp-{port}", port=port, addr="*", **over)


ANY = [_row("0.0.0.0/0"), _row("::/0")]
SSHD_2222 = (0, "port 2222\nlistenaddress 0.0.0.0:2222\nlistenaddress [::]:2222\n", "")


def _rules(**over):
    return _candidate(**{"endpoints": [_ep()], "proxy_ingress": [_page(8443)], "extra_allow": ANY, **over})


class _Box:
    """A box's firewall files and simulated kernel table, changed by sudo or by request."""

    def __init__(self, root, nft, capsys):
        self.root, self.nft, self._capsys = root, nft, capsys
        self.etc, self.run = root / "etc", root / "run"
        self.dirs = {"etc_dir": str(self.etc), "run_dir": str(self.run)}

    def sudo(self, cand, cleanup=False):
        path = self.root / "candidate.json"
        path.write_text(json.dumps(cand))
        rc = fh.op_apply(self.nft, str(path), cleanup=cleanup, **self.dirs)
        self._capsys.readouterr()
        return rc

    def send(self, raw, uid=None):
        """(exit code, answer lines) of one request with these bytes."""
        ours, theirs = socket.socketpair()
        with ours, theirs:
            ours.sendall(raw)
            ours.shutdown(socket.SHUT_WR)
            rc = fh.op_request(self.nft, theirs, os.getuid() if uid is None else uid, **self.dirs)
        return rc, self._capsys.readouterr().out.splitlines()

    def ask(self, cand, left=10.0):
        return self.send(json.dumps({"candidate": cand, "until": self.nft.clock + left}).encode())

    def ask_cleanup(self, name=None, left=10.0):
        name = self.record() if name is None else name
        return self.send(json.dumps({"cleanup": name, "until": self.nft.clock + left}).encode())

    def record(self):
        path = self.etc / "firewall.transition.json"
        return fh.record_hash(json.loads(path.read_text()) if path.exists() else None)

    def files(self):
        """Every file but the lock, with its bytes, and the live table."""
        held = {p.name: p.read_bytes() for d in (self.etc, self.run) if d.exists() for p in d.iterdir()
                if p.name != ".firewall.lock"}
        return held, self.nft.loaded

    def model(self):
        return json.loads((self.etc / "firewall.snapshot.json").read_text())["model"]

    def live(self):
        """(policy, rules) of the live table; it must be the accepted snapshot's and verified."""
        assert fh.op_check(self.nft, **self.dirs) == fh.EXIT_OK
        model = self.nft.models[self.nft.loaded]
        assert model == self.model()
        return model["chain"]["policy"], model["rules"]


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    return _Box(tmp_path, nft_table(monkeypatch), capsys)


def _refused(box, word, ask, *args, **kwargs):
    """The answer of a request that must be refused for `word` and change nothing."""
    before = box.files()
    rc, lines = ask(*args, **kwargs)
    assert rc == REFUSED, lines
    assert word in "\n".join(lines)
    assert lines[-1] == fh.ANSWER_END
    assert box.files() == before                        # nothing written, the live table untouched
    return lines


# --- what an automatic change does ----------------------------------------------------------------------------

def test_a_request_applies_like_the_sudo_command(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    new = _rules(endpoints=[_ep(), _stack(8001, selected=True, deny_default=False)])
    rc, lines = box.ask(new)
    assert (rc, lines[-1]) == (fh.EXIT_OK, fh.ANSWER_END)
    receipt = json.loads((box.run / "check.json").read_text())               # before `live()`, which checks again
    assert (receipt["verdict"], receipt["intent_hash"]) == ("verified", fw.intent_hash(new))
    assert any(r["action"] == "accept" and r.get("port") == 8001 for r in box.live()[1])


SECURE, COMPAT, OFF = {}, {"mode": "compatibility"}, {"off": True}


@pytest.mark.parametrize("then", [SECURE, COMPAT, OFF], ids=["secure", "compatibility", "off"])
@pytest.mark.parametrize("first", [SECURE, COMPAT, OFF], ids=["secure", "compatibility", "off"])
def test_every_move_between_the_modes_passes_with_ssh_open_to_anywhere(box, first, then):
    assert box.sudo(_rules(**first)) == fh.EXIT_OK
    assert box.ask(_rules(**then))[0] == fh.EXIT_OK
    assert box.live()[0] == ("accept" if then else "drop")


def test_off_lets_everything_in_and_is_still_there_after_a_boot(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    assert box.ask(_rules(off=True))[0] == fh.EXIT_OK
    open_table = ("accept", [{"action": "accept", "match": "iif-lo"}])
    assert box.live() == open_table
    box.nft.loaded = None                                                   # a reboot
    assert fh.op_load(box.nft, **box.dirs) == fh.EXIT_OK
    assert box.live() == open_table


def test_a_port_kept_blocked_by_a_transition_is_blocked_again_after_off_and_on(box):
    assert box.sudo(_rules(endpoints=[_stack(9001)])) == fh.EXIT_OK
    moved = _rules(endpoints=[_stack(9002)])
    blocked = lambda: {r["port"] for r in box.live()[1] if r["action"] == "drop" and "port" in r}  # noqa: E731
    assert box.ask(moved)[0] == fh.EXIT_OK
    assert blocked() == {9001, 9002}
    assert box.ask({**moved, "off": True})[0] == fh.EXIT_OK
    assert blocked() == set()
    assert box.ask(moved)[0] == fh.EXIT_OK
    assert blocked() == {9001, 9002}


# --- the SSH rule ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("live,new,word", [
    ({}, {"extra_allow": []}, "port 22"),
    ({}, {"extra_allow": ANY[:1]}, "for ::/0"),
    ({}, {"extra_allow": ANY[1:]}, "for 0.0.0.0/0"),
    ({}, {"extra_allow": [_row(HOME), ANY[1]]}, "for 0.0.0.0/0"),
    ({"extra_allow": [_row(HOME)]}, {"extra_allow": [_row("192.168.178.0/25")]}, f"for {HOME}"),
    ({"extra_allow": [_row(HOME)]}, {"extra_allow": [_row(LAN)]}, f"for {HOME}"),
    ({"extra_allow": [_row(HOME, addr="10.1.1.1")]}, {"extra_allow": []}, f"for {HOME}"),
    ({"extra_allow": [_row(HOME)]}, {"extra_allow": [_row(HOME, addr="10.1.1.1")]}, f"for {HOME}"),
    ({"extra_allow": [], "proxy_ingress": [_page(22, [HOME])]}, {"extra_allow": []}, f"for {HOME}"),
    ({"extra_allow": [_row("0.0.0.0/0", 20, 30)]}, {"extra_allow": [_row("0.0.0.0/0", 23, 30)]}, "port 22"),
    ({"extra_allow": [_row("0.0.0.0/0")]}, {"extra_allow": [_row("0.0.0.0/0", proto="udp")]}, "port 22"),
    ({}, {"endpoints": [_stack(22, selected=True, deny_default=False)]},
     "could close SSH (port 22): a stack listener"),
    ({"mode": "compatibility"}, {"mode": "compatibility", "endpoints": [_stack(22, deny_default=False)]},
     "could close SSH (port 22): a stack listener"),
], ids=["row gone", "ipv6 gone", "ipv4 gone", "narrowed to home", "narrowed by half", "another network",
        "one-address row gone", "all addresses to one", "page port on 22 moved", "range moved off 22",
        "tcp to udp", "open listener on 22", "blocked listener on 22"])
def test_a_request_never_lets_less_into_ssh(box, live, new, word):
    assert box.sudo(_rules(**live)) == fh.EXIT_OK
    moved = {"endpoints": [_ep()], "proxy_ingress": [_page(8443)], **new}
    if "proxy_ingress" in live:         # the moved page port is kept open by the transition; a cleanup drops it
        assert box.ask(_rules(**moved))[0] == fh.EXIT_OK
        _refused(box, word, box.ask_cleanup)
        return
    _refused(box, word, box.ask, _rules(**moved))


@pytest.mark.parametrize("live,new", [
    ([_row(HOME)], ANY),
    ([_row("192.168.178.0/25")], [_row(HOME)]),
    ([_row(HOME, addr="10.1.1.1")], [_row(HOME)]),
    ([_row(HOME)], [_row(HOME), _row(LAN)]),
    (ANY, [_row("0.0.0.0/0", 20, 30), _row("::/0", 20, 30)]),
    ([], [_row(HOME)]),
    ([], []),
], ids=["home to anywhere", "half to home", "one address to all", "one more network", "a range around it",
        "closed to home", "stays closed"])
def test_a_request_may_widen_ssh_or_leave_it(box, live, new):
    assert box.sudo(_rules(extra_allow=live)) == fh.EXIT_OK
    assert box.ask(_rules(extra_allow=new, proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK


def test_the_ports_are_the_ones_sshd_names_and_22(box):
    box.nft.sshd = SSHD_2222
    both = [*ANY, _row("0.0.0.0/0", 2222), _row("::/0", 2222)]
    assert box.sudo(_rules(extra_allow=both)) == fh.EXIT_OK
    _refused(box, "port 2222", box.ask, _rules())
    _refused(box, "port 22)", box.ask, _rules(extra_allow=both[2:]))
    box.nft.sshd = (0, "listenaddress 0.0.0.0:22\nlistenaddress [::]:2222\n", "")
    _refused(box, "port 2222", box.ask, _rules())


def test_a_kept_drop_rule_on_an_ssh_port_is_refused(box):
    # a stack's port was set to sshd's by mistake and applied with sudo; put right, its old port stays blocked
    box.nft.sshd = SSHD_2222
    both = [*ANY, _row("0.0.0.0/0", 2222), _row("::/0", 2222)]
    compat = {"mode": "compatibility", "extra_allow": both}
    assert box.sudo(_rules(endpoints=[_stack(2222, deny_default=False)], **compat)) == fh.EXIT_OK
    _refused(box, "port 2222", box.ask, _rules(endpoints=[_stack(9001, deny_default=False)], **compat))


@pytest.mark.parametrize("sshd", [(255, "", "bad configuration option"), (0, "port 22\n", ""), (124, "", "timeout")],
                         ids=["does not read", "no listen line", "hangs"])
def test_an_sshd_that_does_not_say_its_ports_refuses_every_request(box, sshd):
    assert box.sudo(_rules()) == fh.EXIT_OK
    box.nft.sshd = sshd
    _refused(box, "could not be read", box.ask, _rules(proxy_ingress=[]))
    assert box.sudo(_rules(proxy_ingress=[])) == fh.EXIT_OK                   # the sudo command does not ask sshd


@pytest.mark.parametrize("ssh,word", [([_row(HOME)], "0.0.0.0/0"), (ANY[:1], "::/0"), ([], "0.0.0.0/0")],
                         ids=["home only", "ipv4 only", "no row"])
def test_switching_on_again_with_ssh_not_open_to_anywhere_needs_sudo(box, ssh, word):
    on = _rules(extra_allow=ssh)
    assert box.sudo(on) == fh.EXIT_OK
    assert box.ask(_rules(extra_allow=ssh, proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK     # other changes pass
    assert box.ask({**on, "off": True})[0] == fh.EXIT_OK                                      # and so does off
    _refused(box, word, box.ask, on)
    assert box.sudo(on) == fh.EXIT_OK
    assert box.live()[0] == "drop"


@pytest.mark.parametrize("family,port", [("ipv4", 68), ("ipv6", 546), ("dual", 68)])
def test_a_request_does_not_block_the_boxs_own_dhcp(box, family, port):
    assert box.sudo(_rules()) == fh.EXIT_OK
    _refused(box, f"it could block the DHCP answers this box gets its address from (UDP port {port})", box.ask,
             _rules(endpoints=[_ep(), _stack(port, proto="udp", family=family)]))
    assert box.ask(_rules(endpoints=[_ep(), _stack(port, family=family)]))[0] == fh.EXIT_OK       # TCP is no DHCP


@pytest.mark.parametrize("state", [{"off": True}, {}], ids=["off", "on"])
@pytest.mark.parametrize("port", [68, 546])
def test_a_request_does_not_save_a_dhcp_port_the_next_apply_would_block(box, port, state):
    assert box.sudo(_rules()) == fh.EXIT_OK
    stack = _stack(port, proto="udp", family="dual", deny_default=False)    # no drop in these rules, one in the next
    _refused(box, "it could block the DHCP answers", box.ask, _rules(endpoints=[_ep(), stack], **state))


# --- who may ask, when, and in which form ---------------------------------------------------------------------

@pytest.mark.needs_nonroot
def test_another_user_is_refused_by_the_helper_itself(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    raw = json.dumps({"candidate": _rules(proxy_ingress=[]), "until": box.nft.clock + 10}).encode()
    _refused(box, "may not ask", box.send, raw, uid=os.getuid() + 1)


def test_root_may_ask_too(box):
    class Peer(_Sent):
        uid = 0
    peer = Peer([json.dumps({"cleanup": "x", "until": 5}).encode(), b""])
    assert fh.read_request(peer, 1000) == ({"cleanup": "x", "until": 5}, "")


def _form(**fields):
    return json.dumps(fields).encode()


@pytest.mark.parametrize("raw,word", [
    (b"", "could not be read"), (b"flush ruleset", "could not be read"), (b"\xff\xfe", "could not be read"),
    (b"[" * 100_000, "could not be read"),
    (b"[]", "unknown form"), (_form(candidate={}), "unknown form"), (_form(until=9e9), "unknown form"),
    (_form(candidate={}, until="9"), "unknown form"), (_form(candidate={}, until=True), "unknown form"),
    (b'{"candidate": {}, "until": NaN}', "unknown form"), (b'{"candidate": {}, "until": Infinity}', "unknown form"),
    (_form(cleanup=1, until=9e9), "unknown form"), (_form(cleanup="x", candidate={}, until=9e9), "unknown form"),
    (_form(command="reset", until=9e9), "unknown form"),
], ids=["empty", "rule text", "no utf-8", "nested too deep", "no object", "no deadline", "nothing asked",
        "deadline a text", "deadline a truth value", "deadline no number", "deadline without end",
        "cleanup no name", "both at once", "another command"])
def test_a_request_of_another_form_is_not_read(box, raw, word):
    assert box.sudo(_rules()) == fh.EXIT_OK
    assert _refused(box, word, box.send, raw)[0].startswith(fh.NOT_NOW[1])  # rule-10: the fixed text both sides tell a "not now" answer by


def test_an_unknown_key_in_the_candidate_is_refused(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    _refused(box, "unknown field 'table'", box.ask, {**_rules(), "table": "x"})
    _refused(box, "off must be true", box.ask, {**_rules(), "off": False})
    _refused(box, "off must be true", box.ask, {**_rules(), "off": 1})


def _texts(node, path=()):
    """The path to every text of a candidate that goes into the rules (a band does not)."""
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        if isinstance(value, str) and key != "band":
            yield (*path, key)
        elif isinstance(value, (dict, list)):
            yield from _texts(value, (*path, key))


def _with(cand, path, text):
    cand = copy.deepcopy(cand)
    node = cand
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = text(node[path[-1]])
    return cand


EVERY_TEXT = _rules(
    endpoints=[_stack(8001, selected=True, deny_default=False, allow_cidrs=[HOME]),
               {**_stack(8002, family="ipv6"), "addr": "fe80::1"}],
    proxy_ingress=[_page(8443, ["fd00::/8"], family="ipv6"), _page(8444, ["192.168.178.7"])],
    ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})


@pytest.mark.parametrize("tail", ["\n", "%", "%x", '%\ninclude "shadow"\n', '"', " accept", ";"])
def test_no_text_with_a_tail_gets_into_the_rules_root_loads(box, tail):
    """nft reads the rules as root: an `include` in them makes it read a file, and its error text is the answer."""
    assert box.sudo(EVERY_TEXT) == fh.EXIT_OK
    paths = list(_texts(EVERY_TEXT))
    assert {p[0] for p in paths} == {"mode", "endpoints", "proxy_ingress", "ap", "extra_allow"}
    for path in paths:
        _refused(box, path[0], box.ask, _with(EVERY_TEXT, path, lambda text: text + tail))


@pytest.mark.parametrize("net", ["192.168.178.0/255.255.255.0", "192.168.178.0/024", "10.0.0.0/08", "FD00::/8",
                                 "0:0:0:0:0:0:0:1", "::ffff:a00:1", "1:2:3:4:5:6:1.2.3.4", "10.1.2.3/8"])
def test_a_network_nft_spells_another_way_is_refused_also_while_off(box, net):
    """Off puts no port into the rules, so nft would meet it first at the next On, the sudo command's too."""
    assert box.sudo(_rules()) == fh.EXIT_OK
    page = _page(8443, [net], family="ipv6" if ":" in net else "ipv4")
    _refused(box, "invalid CIDR", box.ask, _rules(off=True, proxy_ingress=[page]))


def test_a_request_over_the_size_limit_is_refused(box, monkeypatch):
    assert box.sudo(_rules()) == fh.EXIT_OK
    monkeypatch.setattr(fh, "MAX_CANDIDATE_BYTES", 2000)
    _refused(box, "too large", box.send, b" " * 2001)


class _Sent:
    """A connection that hands over the given pieces; each recv takes `takes` seconds of the clock."""
    uid = 1000

    def __init__(self, pieces, clock=None, takes=0.0):
        self._pieces, self._clock, self._takes, self._left = iter(pieces), clock, takes, None

    def getsockopt(self, level, name, size):
        assert (level, name) == (socket.SOL_SOCKET, socket.SO_PEERCRED)
        return struct.pack("3i", 1, self.uid, 1)

    def settimeout(self, left):
        self._left = left

    def recv(self, size):
        if self._clock is not None:
            self._clock.advance(min(self._takes, self._left))
            if self._takes >= self._left:
                raise TimeoutError
        return next(self._pieces)


@pytest.mark.parametrize("takes", [60.0, 3.0, 1.0, 0.005],
                         ids=["silent", "a byte, then too slow", "a byte a second", "a byte every 5 ms"])
def test_the_read_ends_five_seconds_after_it_began(fake_clock, monkeypatch, takes):
    monkeypatch.setattr(fh, "time", fake_clock)
    begun = fake_clock.now
    req, why = fh.read_request(_Sent([b" "] * 2000, fake_clock, takes), 1000)
    assert req is None and "too long" in why
    assert fake_clock.now - begun == pytest.approx(5.0, abs=0.01)


def test_a_request_waits_ten_seconds_for_a_running_operation_and_gives_up(box, fake_clock, monkeypatch):
    assert box.sudo(_rules()) == fh.EXIT_OK
    before, begun = box.files(), fake_clock.now
    held = fh.OperationLock(str(box.etc / ".firewall.lock"))
    assert held.acquire()
    raw = json.dumps({"candidate": _rules(proxy_ingress=[]), "until": 9e9}).encode()
    monkeypatch.setattr(fh, "time", fake_clock)
    try:
        rc, lines = box.send(raw)
    finally:
        held.release()
    assert rc == fh.EXIT_BUSY and lines[-1] == fh.ANSWER_END
    assert lines[0].startswith(fh.NOT_NOW[0])  # rule-10: the fixed text both sides tell a "not now" answer by
    assert 10.0 <= fake_clock.now - begun < 11.0
    assert box.files() == before


def test_the_first_apply_is_never_a_request(box):
    _refused(box, "no firewall has been applied yet", box.ask, _rules())
    _refused(box, "no firewall has been applied yet", box.ask_cleanup, "x")
    assert box.files() == ({}, None)


@pytest.mark.parametrize("change", ["changed", "gone"])
def test_rules_somebody_else_changed_are_not_overwritten(box, change):
    assert box.sudo(_rules()) == fh.EXIT_OK
    saved = _rules(proxy_ingress=[_page(9443)])
    if change == "gone":
        box.nft.loaded = None
    else:                                                       # the same owner's table with other rules
        text = fh.render_nft_text({**copy.deepcopy(box.model()), "rules": []})
        box.nft.loaded = text
    _refused(box, "not the ones applied last", box.ask, saved)
    _refused(box, "not the ones applied last", box.ask_cleanup)
    assert box.sudo(saved) == fh.EXIT_OK
    box.live()


def test_a_request_past_its_deadline_changes_nothing(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    assert box.ask(_rules(proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK            # 8443 kept: a transition
    _refused(box, fh.NOT_NOW[0], box.ask, _rules(off=True), left=-0.1)
    _refused(box, fh.NOT_NOW[0], box.ask_cleanup, left=-0.1)


@pytest.mark.parametrize("what", ["candidate", "cleanup"])
def test_a_deadline_that_passes_during_the_checks_counts(box, monkeypatch, what):
    assert box.sudo(_rules()) == fh.EXIT_OK
    assert box.ask(_rules(proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK
    real = box.nft.run

    def slow_check(argv, timeout=30.0, stdin_text=None):
        if argv[:2] == ["nft", "-c"]:
            box.nft.clock += 4.0
        return real(argv, timeout, stdin_text)
    monkeypatch.setattr(box.nft, "run", slow_check)
    ask = (lambda left: box.ask(_rules(off=True), left)) if what == "candidate" else (
        lambda left: box.ask_cleanup(left=left))
    _refused(box, fh.NOT_NOW[0], ask, 3.0)
    assert ask(5.0)[0] == fh.EXIT_OK


def test_a_client_that_leaves_before_the_answer_leaves_a_finished_apply(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    ours, theirs = socket.socketpair()
    ours.sendall(json.dumps({"candidate": _rules(off=True), "until": box.nft.clock + 10}).encode())
    ours.close()
    answer = theirs.makefile("w")                           # the answer goes into the socket, as in the unit
    with theirs, contextlib.redirect_stdout(answer):
        assert fh.op_request(box.nft, theirs, os.getuid(), **box.dirs) == fh.EXIT_OK
    with pytest.raises(BrokenPipeError):
        answer.close()
    assert box.live()[0] == "accept"
    assert not [n for n in box.files()[0] if "journal" in n or "staging" in n]


# --- the cleanup ----------------------------------------------------------------------------------------------

def test_a_cleanup_ends_the_transition_it_names(box):
    assert box.sudo(_rules()) == fh.EXIT_OK
    assert box.ask(_rules(proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK
    ports = lambda: {r.get("port") for r in box.live()[1]}  # noqa: E731
    assert {8443, 9443} <= ports()
    assert box.ask_cleanup()[0] == fh.EXIT_OK
    assert 9443 in ports() and 8443 not in ports()
    assert not (box.etc / "firewall.transition.json").exists()


def test_a_cleanup_named_for_an_older_transition_changes_nothing(box):
    # while off, two transitions have the same live rules; only the record tells them apart
    assert box.sudo(_rules(off=True, proxy_ingress=[_page(8443)])) == fh.EXIT_OK
    assert box.ask(_rules(off=True, proxy_ingress=[_page(9443)]))[0] == fh.EXIT_OK
    first, live = box.record(), box.live()
    assert box.ask(_rules(off=True, proxy_ingress=[_page(9444)]))[0] == fh.EXIT_OK
    assert box.live() == live and box.record() != first
    _refused(box, fh.NOT_NOW[0], box.ask_cleanup, first)
    assert box.ask_cleanup()[0] == fh.EXIT_OK
    assert box.record() == fh.record_hash(None)


@pytest.mark.parametrize("by", ["sudo", "request"])
def test_a_cleanup_takes_the_settings_applied_last(box, by):
    # the candidate file of the last sudo apply is older than a later request's settings
    old, new = _rules(), _rules(proxy_ingress=[_page(9443)])
    assert box.sudo(old) == fh.EXIT_OK
    assert box.ask(new)[0] == fh.EXIT_OK
    assert (box.sudo(old, cleanup=True) if by == "sudo" else box.ask_cleanup()[0]) == fh.EXIT_OK
    snap = json.loads((box.etc / "firewall.snapshot.json").read_text())
    assert (snap["candidate"], snap["transitional"]) == (new, False)


# --- how root starts it ---------------------------------------------------------------------------------------

def test_the_unit_starts_the_helper_with_the_uid_it_was_rendered_for(monkeypatch):
    start = next(ln for ln in fw.render_request_unit(1234).splitlines() if ln.startswith("ExecStart="))  # rule-10: finds the line; it is compared whole below
    assert start == f"ExecStart={fw.HELPER_DEST} request 1234"
    seen = []
    monkeypatch.setattr(fh.os, "geteuid", lambda: 0)
    monkeypatch.setattr(fh.socket, "socket", lambda *, fileno: f"fd {fileno}")
    monkeypatch.setattr(fh, "op_request", lambda sysx, conn, allowed_uid, **dirs: seen.append((conn, allowed_uid)) or 0)
    assert fh.main(start.split()[1:]) == 0
    assert seen == [("fd 0", 1234)]
