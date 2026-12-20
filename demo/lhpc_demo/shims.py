"""Browser shims installed BEFORE lhpc is imported. Pyodide lacks a few POSIX modules that
lhpc imports at module load (fcntl, grp); in a single browser tab their real behaviour is meaningless. Its socket
module reads no IPv6 address, which the check of the firewall settings needs."""
from __future__ import annotations

import ipaddress
import socket
import sys
import types


def install() -> None:
    # fcntl: file locking is a no-op in a single-tab, single-process WASM runtime.
    if "fcntl" not in sys.modules:
        m = types.ModuleType("fcntl")
        m.LOCK_EX, m.LOCK_SH, m.LOCK_UN, m.LOCK_NB = 2, 1, 8, 4
        m.flock = lambda *a, **k: None
        m.lockf = lambda *a, **k: None
        m.fcntl = lambda *a, **k: 0
        m.ioctl = lambda *a, **k: 0
        sys.modules["fcntl"] = m
    # grp: a browser tab has no groups. KeyError is grp's own answer for an unknown group, and every lhpc caller
    # handles it (an unnamed group reads as UNKNOWN). Imported first: on CPython the real module stays.
    try:
        import grp  # noqa: F401
    except ImportError:
        g = types.ModuleType("grp")

        def _unknown(*_a):
            raise KeyError("no groups in the browser demo")
        g.getgrgid = g.getgrnam = _unknown
        g.getgrall = list
        sys.modules["grp"] = g
    # IPv6 addresses as text: Pyodide is built without IPv6, so its socket refuses them, and with them the default
    # firewall settings. On a Python with IPv6 the real functions stay.
    if not socket.has_ipv6:
        pton, ntop = socket.inet_pton, socket.inet_ntop

        def _inet_pton(family, text):
            if family != socket.AF_INET6:
                return pton(family, text)
            try:
                if "%" not in text:                  # a zone (fe80::1%wlan0) is no address for the real function
                    return ipaddress.IPv6Address(text).packed
            except ipaddress.AddressValueError:
                pass
            raise OSError("illegal IP address string passed to inet_pton")
        socket.inet_pton = _inet_pton
        socket.inet_ntop = lambda family, packed: (
            str(ipaddress.IPv6Address(packed)) if family == socket.AF_INET6 else ntop(family, packed))
