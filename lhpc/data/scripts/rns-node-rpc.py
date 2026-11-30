#!/usr/bin/env python3
"""One request to the running Reticulum node's RPC: its interface list, or attach / detach / reload one interface.

Usage: rns-node-rpc.py <config dir> interface_stats
       rns-node-rpc.py <config dir> attach_interface|detach_interface|reload_interface <name>

Run by the node's own venv python with -I. It asks the node the way RNS's own client asks a shared instance (RNS 1.6.1
Reticulum.py): the address from the config's [reticulum] (:592-614, :873-885: `shared_instance_type = tcp` ->
127.0.0.1:<instance_control_port, default 37429> AF_INET, else the abstract socket \\0rns/<instance_name, default
"default">/rpc AF_UNIX; :392-397), the key = a valid hex `rpc_key`, else (none, or an invalid one: :616-622) the full
hash of the transport identity's private key in <config dir>/storage/transport_identity (:399-400), ONE authenticated
connection (:1665-1666), one request (:1733, :2320-2345), one answer. Unlike rnstatus, it never binds a port and never
constructs RNS.Reticulum: when the node does not answer, no second instance brings the config's interfaces up.

Exit 0: done (interface_stats prints {"interfaces": [{"name": str, "status": bool}, ...]} as JSON). Exit 1: the node
refused the change or does not have the interface (rnstatus's words, rnstatus.py :181-209). Exit 2: no answer (refused,
not authenticated, no identity, an answer not of the pin's shape (:1920), RNS not importable), one stderr line.
RNS's RPC is internal, not a documented interface: a change fails as exit 2, never a false answer; CI re-proves the
wire on the pinned RNS (.github/scripts/check-node-rpc.py).
"""
import json
import sys

VERBS = {"attach_interface": "attach", "detach_interface": "detach", "reload_interface": "reload"}


def _address(conf):
    if str(conf.get("shared_instance_type", "")).lower() == "tcp":
        return ("127.0.0.1", int(conf.get("instance_control_port", 37429))), "AF_INET"
    return "\0rns/" + str(conf.get("instance_name", "default")) + "/rpc", "AF_UNIX"


def _key(RNS, conf, config_dir):
    try:
        return bytes.fromhex(conf["rpc_key"])
    except (KeyError, TypeError, ValueError):
        identity = RNS.Identity.from_file(config_dir + "/storage/transport_identity")
        return RNS.Identity.full_hash(identity.get_private_key())


def _ask(config_dir, request):
    import multiprocessing.connection as mc

    import RNS
    import RNS.vendor.umsgpack as mp
    from RNS.vendor.configobj import ConfigObj
    RNS.loglevel = RNS.LOG_NONE                         # RNS logs to stdout: this client's stdout is its answer only
    conf = ConfigObj(config_dir + "/config").get("reticulum", {})
    address, family = _address(conf)
    with mc.Client(address, family=family, authkey=_key(RNS, conf, config_dir)) as conn:
        conn.send_bytes(mp.packb(request))
        return mp.unpackb(conn.recv_bytes())


def main(argv):
    if len(argv) == 3 and argv[2] == "interface_stats":
        request = {"get": "interface_stats"}
    elif len(argv) == 4 and argv[2] in VERBS:
        request = {"manage": argv[2], "name": argv[3]}
    else:
        print("usage: rns-node-rpc.py <config dir> interface_stats | " + "|".join(VERBS) + " <name>", file=sys.stderr)
        return 2
    try:
        answer = _ask(argv[1], request)
    except Exception as e:                                  # refused, not authenticated, no identity, no RNS
        print(f"no answer: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if "get" in request:
        ifaces = answer.get("interfaces") if isinstance(answer, dict) else None
        if not (isinstance(ifaces, list) and all(isinstance(i, dict) and type(i.get("name")) is str
                                                 and type(i.get("status")) is bool for i in ifaces)):
            print("no answer: interface_stats is no list of interfaces each with a str name and a bool status",
                  file=sys.stderr)
            return 2
        print(json.dumps({"interfaces": [{"name": i["name"], "status": i["status"]} for i in ifaces]}))
        return 0
    verb, name = VERBS[request["manage"]], request["name"]
    if answer is True:
        print(f"Interface {name} was {verb}ed")
        return 0
    if answer is False:
        print(f"Could not {verb} interface {name}")
        return 1
    if answer is None:
        print(f"The interface {name} does not exist")
        return 1
    print(f"no answer: {request['manage']} answered {type(answer).__name__}, not a bool or None", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
