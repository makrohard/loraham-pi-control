"""Canaries of the network check in the socket guard (rule D6, tests/af_unix_path_guard.py): each fails when the
guard stops refusing or recording an in-process TCP/IP `connect` or `connect_ex` to anything but loopback (an IPv4
or IPv6 literal, or a host name judged by its text), or when it refuses a loopback connect (its host a str or ASCII bytes), `localhost`, a UDP
connect (it sends nothing), a local bind or an AF_UNIX connect. Each refusal canary calls the guarded method itself, so no other layer refuses first."""
from __future__ import annotations

import socket

import pytest


def _one_hit(af_unix_hits, endpoint):
    """The single recorded refusal names rule D6 and the exact endpoint; its wording is not the contract."""
    assert len(af_unix_hits) == 1, af_unix_hits
    words = af_unix_hits[0].split()
    assert (words[0], endpoint in words) == ("D6:", True), af_unix_hits
    af_unix_hits.clear()                              # checked: the teardown must not fail this test


def _refused(af_unix_hits, family, address, method="connect"):
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(1)                               # a hang bound only (C10): the guard refuses before the call
        with pytest.raises(AssertionError, match=r"^D6: "):
            getattr(s, method)(address)
    _one_hit(af_unix_hits, f"{address[0]}:{address[1]}")


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_a_non_loopback_ipv4_connect_is_refused_and_recorded(af_unix_hits, method):
    _refused(af_unix_hits, socket.AF_INET, ("192.0.2.1", 9), method)


def test_a_host_name_is_refused_by_its_text(af_unix_hits):
    _refused(af_unix_hits, socket.AF_INET, ("example.invalid", 80))


def test_a_non_loopback_ipv6_connect_is_refused(af_unix_hits):
    _refused(af_unix_hits, socket.AF_INET6, ("2001:db8::1", 9))


def test_a_refusal_the_caller_swallows_is_still_recorded(af_unix_hits):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.connect(("192.0.2.1", 9))
        except Exception:                             # code under test that catches everything
            pass
    _one_hit(af_unix_hits, "192.0.2.1:9")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", b"127.0.0.1", b"localhost"])
def test_a_loopback_connect_passes(af_unix_hits, host):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        srv.settimeout(5)                             # a hang bound only (C10)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as c:
            c.settimeout(5)
            c.connect((host, srv.getsockname()[1]))
            srv.accept()[0].close()
    assert af_unix_hits == []


def test_a_udp_connect_passes(af_unix_hits):
    """A UDP connect sends nothing, it only picks a route: the product's own-address lookup does it to TEST-NET-1."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
        except OSError:                               # a host with no route at all: still not the guard
            pass
    assert af_unix_hits == []

def test_a_bind_to_any_address_passes(af_unix_hits):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        assert s.getsockname()[1] > 0
    assert af_unix_hits == []


def test_an_af_unix_connect_passes(short_tmp_path, af_unix_hits):
    path = str(short_tmp_path / "n.sock")
    with socket.socket(socket.AF_UNIX) as srv:
        srv.bind(path)
        srv.listen(1)
        with socket.socket(socket.AF_UNIX) as c:
            c.connect(path)
    assert af_unix_hits == []
