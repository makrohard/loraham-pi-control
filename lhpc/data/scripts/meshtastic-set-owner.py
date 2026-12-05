#!/usr/bin/env python3
"""Set the Meshtastic node's owner (long and short name) and close only after the node's replies arrived.

Usage: meshtastic-set-owner.py --host HOST:PORT --set-owner LONG --set-owner-short SHORT [--timeout SECONDS]

Run by the managed Meshtastic CLI's venv python with -I as the start's node identity step. Setting the owner first
makes the library ask the local node for an admin passkey, and the CLI's `--set-owner` closes without reading
that reply, so the node hands it to the next client. This script uses the library's public API only (TCPInterface,
Node.setOwner and the "meshtastic.receive" topic) and closes once its own connection has seen both replies: an admin
packet and the routing reply to its set_owner packet, which must be an ack by the library's own test (no errorReason,
or "NONE").

Exit 0: the owner is set and acknowledged. Exit 1: the node refused it, or a reply did not come in time. Every run
that reaches its verdict prints one stderr line (the post-start log keeps only a step's stderr): what failed, or the
admin packets seen before / after set_owner was called; a connection or library error exits non-zero with its
traceback. A later library that no longer asks for the passkey sends no admin packet, so this exits 1: the pinned CLI
version makes that show on the release checks of that version bump.
"""
import argparse
import sys
import threading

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


def main(argv):
    ap = argparse.ArgumentParser(prog="meshtastic-set-owner.py")
    ap.add_argument("--host", required=True, help="HOST:PORT of meshtasticd's API")
    ap.add_argument("--set-owner", required=True, dest="long_name")
    ap.add_argument("--set-owner-short", required=True, dest="short_name")
    ap.add_argument("--timeout", type=float, default=30.0)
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
    print(line, file=sys.stderr)                # the post-start runner keeps only a step's stderr
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
