#!/usr/bin/env python3
"""Set the Meshtastic node's owner (long and short name) and close only after the node's replies arrived.

Usage: meshtastic-set-owner.py --host HOST:PORT --set-owner LONG --set-owner-short SHORT [--timeout SECONDS]
       [--reboot-timeout SECONDS] [--back-timeout SECONDS]

Run by the managed Meshtastic CLI's venv python with -I as the start's node identity step. Setting the owner first
makes the library ask the local node for an admin passkey, and the CLI's `--set-owner` closes without reading
that reply, so the node hands it to the next client. This script uses the library's public API only (TCPInterface,
Node.setOwner and the "meshtastic.receive" topic) and closes once its own connection has seen both replies: an admin
packet and the routing reply to its set_owner packet, which must be an ack by the library's own test (no errorReason,
or "NONE").

Then it waits out the node's reboot. meshtasticd reboots 7 s after an owner write and after a GPS-mode (Position)
config write, even an unchanged one, so after LHPC's post-start writes a reboot is pending; the library publishes no
event for it, and a client in its gap fails. This step comes last and its owner write re-arms that 7 s, so the one
reboot comes after it: once its own connection is closed (meshtasticd serves one API client at a time), the script
opens a plain connection to the API port and reads it until the node closes it (the reboot), then waits until the
port accepts again. A refused connection means the reboot has begun; no close within --reboot-timeout (20 s) means
no reboot is pending.

Exit 0: the owner is set and acknowledged, and the node's API is up after its reboot (or no reboot came). Exit 1:
the node refused it, a reply did not come in time, or the API did not come back within --back-timeout (30 s). Every run
that reaches its verdict prints one stderr line (the post-start log keeps only a step's stderr): what failed, or the
admin packets seen before / after set_owner was called; a connection or library error exits non-zero with its
traceback. A later library that no longer asks for the passkey sends no admin packet, so this exits 1: the pinned CLI
version makes that show on the release checks of that version bump.
"""
import argparse
import sys
import threading
from socket import create_connection
from time import monotonic, sleep

# The API port's plain connections (create_connection) and the reboot wait's clock (monotonic, sleep) are read
# through these module names, so a test injects its own.

Event = threading.Event                       # the wait's event; a test injects its own


class Replies:
    """What the connection has seen; the listener runs on the library's publishing thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.done = Event()
        self.sent_id = None
        self.owner_called = False
        self.admin = [0, 0]                   # admin packets seen before / after set_owner was called
        self.routing = {}                     # requestId -> "ACK" or the error reason

    def on_packet(self, packet, interface):
        decoded = packet.get("decoded") or {}
        with self.lock:
            if decoded.get("portnum") == "ADMIN_APP":
                self.admin[self.owner_called] += 1
            elif decoded.get("portnum") == "ROUTING_APP" and decoded.get("requestId") is not None:
                routing = decoded.get("routing")
                ack = routing is not None and routing.get("errorReason", "NONE") == "NONE"
                self.routing[decoded["requestId"]] = "ACK" if ack else (routing or {}).get("errorReason", "no reason")
            self._check()

    def sent(self, packet_id):
        with self.lock:
            self.sent_id = packet_id
            self._check()

    def _check(self):
        reply = self.routing.get(self.sent_id) if self.sent_id is not None else None
        if reply is not None and (reply != "ACK" or sum(self.admin)):
            self.done.set()

    def verdict(self):
        """(exit code, the one line to print)."""
        with self.lock:
            reply = self.routing.get(self.sent_id)
            seen = f"admin packets before/after set_owner: {self.admin[0]}/{self.admin[1]}"
            if reply is not None and reply != "ACK":
                return 1, f"set_owner refused by the node: {reply}"
            missing = [what for what, ok in (("no ack", reply == "ACK"), ("no admin reply", sum(self.admin))) if not ok]
            if missing:
                return 1, f"set_owner: {' and '.join(missing)} from the node ({seen})"
            return 0, f"owner set and acknowledged ({seen})"


def await_reboot(host, port, reboot_timeout, back_timeout):
    """(exit code, line suffix) once the node's pending reboot is over and its API port accepts again."""
    start = monotonic()
    try:
        watch = create_connection((host, port), 2)
    except OSError:
        pass                                  # refused or reset: the reboot has begun
    else:
        try:
            watch.settimeout(reboot_timeout)
            while watch.recv(4096):           # the node sends nothing unasked; b"" = it closed us (the reboot)
                pass
        except TimeoutError:
            return 0, f"no reboot within {reboot_timeout:g} s"
        except OSError:
            pass                              # a reset instead of a close: the reboot as well
        finally:
            watch.close()
    deadline = monotonic() + back_timeout
    while True:
        try:
            create_connection((host, port), 1).close()
            return 0, f"node rebooted, API back after {monotonic() - start:.1f} s"
        except OSError:
            if monotonic() >= deadline:
                return 1, f"node rebooted, API not back within {back_timeout:g} s"
            sleep(0.2)


def main(argv):
    ap = argparse.ArgumentParser(prog="meshtastic-set-owner.py")
    ap.add_argument("--host", required=True, help="HOST:PORT of meshtasticd's API")
    ap.add_argument("--set-owner", required=True, dest="long_name")
    ap.add_argument("--set-owner-short", required=True, dest="short_name")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--reboot-timeout", type=float, default=20.0)
    ap.add_argument("--back-timeout", type=float, default=30.0)
    args = ap.parse_args(argv)
    host, _, port = args.host.rpartition(":")

    from meshtastic.tcp_interface import TCPInterface
    from pubsub import pub

    replies = Replies()
    pub.subscribe(replies.on_packet, "meshtastic.receive")   # before connecting: a reply queued for us is seen too
    iface = TCPInterface(host, portNumber=int(port))
    try:
        with replies.lock:
            replies.owner_called = True
        sent = iface.localNode.setOwner(long_name=args.long_name, short_name=args.short_name)
        replies.sent(sent.id)
        replies.done.wait(args.timeout)
    finally:
        iface.close()
    rc, line = replies.verdict()
    if rc == 0:
        rc, after = await_reboot(host, int(port), args.reboot_timeout, args.back_timeout)
        line = f"{line}; {after}"
    print(line, file=sys.stderr)                # the post-start runner keeps only a step's stderr
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
