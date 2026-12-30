"""Start MeshChat with two changes in LXMF: meshchat.py <MeshChat's options>, by MeshChat's Python, in its folder

It has the name of the file it runs, so LHPC knows a running MeshChat by one name, also one from before this file.

- MeshChat reads the address of its own propagation node for its settings. LXMF 1.3.0 and newer have none while that node
  is off, and the settings fail to load.
- Each step up in a stamp's cost doubles the work. A message to a contact or a propagation node that asks for more than
  MAX_STAMP_COST, or for no number, fails at once, and the page shows it."""
import os
import runpy
import sys

import LXMF
import RNS

MAX_STAMP_COST = 26

lxmf_generate_stamp = LXMF.LXStamper.generate_stamp
lxmf_router_init = LXMF.LXMRouter.__init__


class NodeOff:
    """The own propagation node while it is off: only its address. LXMF still finds no node (`if not ...`)."""
    def __init__(self, identity):
        self.hexhash = RNS.Destination.hash(identity, "lxmf", "propagation").hex()

    def __bool__(self):
        return False


def router_init(router, *args, **kwargs):
    lxmf_router_init(router, *args, **kwargs)
    if router.propagation_destination is None:
        router.propagation_destination = NodeOff(router.identity)


def generate_stamp(message_id, stamp_cost, **kwargs):
    if type(stamp_cost) in (int, float) and 0 <= stamp_cost <= MAX_STAMP_COST:
        return lxmf_generate_stamp(message_id, stamp_cost, **kwargs)
    RNS.log(f"No stamp for {RNS.prettyhexrep(message_id)}: its cost {stamp_cost} is no number from 0 to {MAX_STAMP_COST}",
            RNS.LOG_ERROR)
    return None, 0


LXMF.LXMRouter.__init__ = router_init
LXMF.LXStamper.generate_stamp = generate_stamp

if __name__ == "__main__":
    sys.path[0] = os.getcwd()                    # MeshChat's own modules, not this file's folder
    runpy.run_path(os.path.join(os.getcwd(), "meshchat.py"), run_name="__main__")
