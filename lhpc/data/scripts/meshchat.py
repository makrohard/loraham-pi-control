"""Start MeshChat with three changes in LXMF: meshchat.py <MeshChat's options>, by MeshChat's Python, in its folder

It has the name of the file it runs, so LHPC knows a running MeshChat by one name, also one from before this file.

- MeshChat reads the address of its own propagation node for its settings. LXMF 1.3.0 and newer have none while that node
  is off, and the settings fail to load.
- A contact with LXMF before 1.3.0 and a propagation node with LXMF before 1.3.1 take only stamps of an older form, which
  is slow to make. Each gets the form that its last announce shows it takes.
- Each step up in a stamp's cost doubles the work. A message that needs a stamp with a cost above MAX_STAMP_COST, or
  MAX_OLD_STAMP_COST for the older form, or with one that is no number, fails, and the page shows it."""
import math
import os
import runpy
import sys

import LXMF
import RNS
from RNS.vendor import umsgpack as msgpack

MAX_STAMP_COST = 26
MAX_OLD_STAMP_COST = 20
OLD_ROUNDS_CONTACT, OLD_ROUNDS_NODE = 3000, 1000      # what the older form is made with, as LXMF 1.2.1 has it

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
    generate_stamp.router = router
    if router.propagation_destination is None:
        router.propagation_destination = NodeOff(router.identity)


def takes_new_stamps(destination_hash):
    """What the last announce shows. A node's names its LXMF version. A contact's has a fourth part from 1.3.0 on; the next
    form that 1.3.2 has ready has three parts and the cost with decimals (8.0), where 1.2.1 has a whole number. (With 1.3.0
    and a Reticulum before 1.6.2 a contact takes only the older form; its announce does not tell its Reticulum.)"""
    try:
        announced = msgpack.unpackb(RNS.Identity.recall_app_data(destination_hash))
        if len(announced) < 7:
            return len(announced) > 3 or type(announced[1]) is float
        return tuple(int(n) for n in announced[6][0].split(".")) >= (1, 3, 1)
    except Exception:
        return False


def old_rounds(message_id):
    """The rounds for a stamp of the older form, or 0: LXMF asks for a contact's stamp by the message's id, for a node's
    by its transient id, and for a key to another node by neither."""
    router = generate_stamp.router
    waiting = dict(router.pending_deferred_stamps)
    if message_id in waiting:
        return 0 if takes_new_stamps(waiting[message_id].destination_hash) else OLD_ROUNDS_CONTACT
    if any(message.transient_id == message_id for message in waiting.values()):
        return 0 if takes_new_stamps(router.get_outbound_propagation_node()) else OLD_ROUNDS_NODE
    return 0


def generate_stamp(message_id, stamp_cost, **kwargs):
    """Until MeshChat is built again it has LXMF 1.2.1, which makes only the older form, and only for whole costs. A key
    to another node takes 25 rounds there, so it keeps the higher limit."""
    rounds = old_rounds(message_id) or kwargs.get("expand_rounds", LXMF.LXStamper.WORKBLOCK_EXPAND_ROUNDS)
    older = rounds >= OLD_ROUNDS_NODE
    limit = MAX_OLD_STAMP_COST if older else MAX_STAMP_COST
    if type(stamp_cost) in (int, float) and 0 <= stamp_cost <= limit:
        kwargs["expand_rounds"] = rounds
        return lxmf_generate_stamp(message_id, math.ceil(stamp_cost) if rounds else stamp_cost, **kwargs)
    RNS.log(f"No stamp for {RNS.prettyhexrep(message_id)}: its cost {stamp_cost} is no number from 0 to {limit}",
            RNS.LOG_ERROR)
    return None, 0


LXMF.LXMRouter.__init__ = router_init
LXMF.LXStamper.generate_stamp = generate_stamp

if __name__ == "__main__":
    sys.path[0] = os.getcwd()                    # MeshChat's own modules, not this file's folder
    runpy.run_path(os.path.join(os.getcwd(), "meshchat.py"), run_name="__main__")
