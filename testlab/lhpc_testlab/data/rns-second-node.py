#!/usr/bin/env python3
"""A second Reticulum node that announces itself to the running one over its client-access port.

Usage: rns-second-node.py <own config dir> <host> <port>

Run by the node's own venv python with -I. It is a node of its own, not a client of the shared instance: its config
shares nothing (`share_instance = No`, so it binds no port) and has one interface, a TCPClientInterface to
<host>:<port>, so it can bring no radio up. Connected, it asks Reticulum to announce one destination and prints
`announcing <destination hash>`. The announce itself follows: Reticulum (1.6.2) sends it once it has computed the
stamp the running node requires, a proof of work of random length (seconds). `destination_value` asks for no more than
the required cost instead of the default 25.0. The caller waits for the path; this node stays connected until its
stdin closes, because the running node drops the interface when the connection ends.

Exit 0: connected and announcing. Exit 2: not connected or not started, one stderr line.
"""
import os
import sys
import time

MARKER = "announcing"
CONNECT_S = 30.0


def _config(host, port):
    return "\n".join(["[reticulum]", "  share_instance = No", "  enable_transport = No",
                      "[stamps]", "  destination_value = 23.5", "[interfaces]",
                      "  [[Running node]]", "    type = TCPClientInterface", "    enabled = yes",
                      f"    target_host = {host}", f"    target_port = {port}", ""])


def main(argv):
    if len(argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    config_dir, host, port = argv[1:]
    try:
        import RNS
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config"), "w") as f:
            f.write(_config(host, port))
        reticulum = RNS.Reticulum(configdir=config_dir, loglevel=RNS.LOG_ERROR)     # held: the node lives with it
        deadline = time.monotonic() + CONNECT_S
        while not any(i.online for i in RNS.Transport.interfaces):
            if time.monotonic() > deadline:
                raise ConnectionError(f"{host}:{port} did not accept a connection")
            time.sleep(0.1)
        destination = RNS.Destination(RNS.Identity(), RNS.Destination.IN, RNS.Destination.SINGLE, "lhpc", "testlab")
        destination.announce()
    except Exception as exc:                             # every way of not being connected is exit 2
        print(f"not connected: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(MARKER, destination.hash.hex(), flush=True)
    sys.stdin.read()
    del reticulum
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
