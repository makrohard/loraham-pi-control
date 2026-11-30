#!/usr/bin/env python3
"""One path request for <dest>, sent THROUGH the running Reticulum node by a client with no interface of its own.

Usage: rns-path-request.py <node config dir> <rns-node-rpc.py> <client dir> <dest hex>

Run by the node's own venv python with -I. RNS's command-line clients (rnpath, ...) construct a Reticulum from the
node's config: when the node's shared port is free or taken but refusing connections, they bring the node's interfaces
(the radio) up in an instance of their own (RNS 1.6.1). This client writes <client dir>/config (mode 0600: it carries
the node's RPC key) with the node's instance fields, the node's RPC key (rns-node-rpc.py's own derivation) and an
EMPTY [interfaces], requires the shared instance (Reticulum.py :486-493) and sends one path request through it.

Exit 0: attached and requested. It prints the line `path request sent through the node` and then stays attached
until its stdin closes: RNS sends a client's frame from its own I/O loop (LocalInterface.py :217-222), so a client
that exits at once can lose it. The caller closes stdin once it saw the TX it waits for.
Exit 2: not attached (no shared instance, the port refuses connections, no key), one stderr line.
"""
import importlib.util
import os
import sys

MARKER = "path request sent through the node"
FIELDS = ("shared_instance_type", "instance_name", "shared_instance_port", "instance_control_port")


def _node_key(RNS, conf, node_dir, rpc_script):
    spec = importlib.util.spec_from_file_location("rns_node_rpc", rpc_script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._key(RNS, conf, node_dir)


def _write_client_config(RNS, node_dir, rpc_script, client_dir):
    from RNS.vendor.configobj import ConfigObj
    conf = ConfigObj(os.path.join(node_dir, "config")).get("reticulum", {})
    key = _node_key(RNS, conf, node_dir, rpc_script)
    lines = ["[reticulum]", *(f"  {k} = {conf[k]}" for k in FIELDS if k in conf), f"  rpc_key = {key.hex()}",
             "[interfaces]", ""]
    os.makedirs(client_dir, exist_ok=True)
    fd = os.open(os.path.join(client_dir, "config"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)                                 # a file left by an earlier run keeps its mode otherwise
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines))


def main(argv):
    if len(argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    node_dir, rpc_script, client_dir, dest = argv[1:]
    try:
        destination = bytes.fromhex(dest)
        import RNS
        _write_client_config(RNS, node_dir, rpc_script, client_dir)
        reticulum = RNS.Reticulum(configdir=client_dir, loglevel=RNS.LOG_ERROR, require_shared_instance=True)
        if not reticulum.is_connected_to_shared_instance:
            raise ConnectionError("the node's shared instance port refuses connections")
    except Exception as exc:                             # every way of not being attached is exit 2
        print(f"not attached: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    RNS.Transport.request_path(destination)
    print(MARKER, flush=True)
    sys.stdin.read()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
