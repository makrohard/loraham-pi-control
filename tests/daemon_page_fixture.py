"""The daemon's own radio settings page in web tests: a daemon per radio that keeps what it is sent (`LiveDaemon`), the page's
form as a browser posts it (`form`), and a client stack that runs on a radio (`runs`)."""
import dataclasses

from htmlq import parse

from lhpc.core import radio_start
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

PATH = "/stacks/daemon/daemon-params"
STATUS = ("TXMODE", "TXQUEUE", "CADMONITOR", "CADRSSI", "CADWAIT", "CADIDLE", "CADTXAFTERTIMEOUT")
RADIO = ("MODE", "FREQ", "SF", "BW", "CR", "PREAMBLE", "SYNC", "CRC", "LDRO", "POWER")
LIVE = {"TXMODE": "MANAGED", "TXQUEUE": "1", "CADMONITOR": "0", "CADRSSI": "-90", "CADWAIT": "1500", "CADIDLE": "250",
        "CADTXAFTERTIMEOUT": "0", "MODE": "LORA", "FREQ": "869.618", "SF": "8", "BW": "62.5", "CR": "8", "PREAMBLE": "16",
        "SYNC": "0x12", "CRC": "1", "LDRO": "0", "POWER": "14"}


@dataclasses.dataclass
class LiveDaemon(FakeSystem):
    """`radios`: {rid: {PARAM: value}} of daemon 1.5.0; a SET changes them and is recorded in `sets` as (rid, "PARAM=value").
    `state`: the RADIO field, `radio_state` that of `GET RADIO` when it differs. `reports` False: a daemon before 1.5.0, which has no `GET RADIO`."""
    radios: dict = dataclasses.field(default_factory=dict)
    sets: list = dataclasses.field(default_factory=list)
    state: str = "READY"
    radio_state: str = ""
    reports: bool = True

    def request(self, path, payload, timeout, max_bytes):
        rid, line = path.rpartition("-")[2].removesuffix(".sock"), payload.decode().strip()
        live = self.radios.get(rid)
        if live is None:
            raise ConnectionRefusedError(path)
        if line.startswith("SET "):
            name, _, value = line[4:].partition("=")
            live[name] = value
            self.sets.append((rid, line[4:]))
            return b"OK\n"
        if line == "GET STATUS":
            extra = " RADIOERR=0" if self.reports else ""
            return f"STATUS ID={rid} BOUND=- RADIO={self.state}{extra} {_fields(live, STATUS)}\n".encode()
        if line == "GET RADIO" and self.reports:
            return f"RADIO RADIO={self.radio_state or self.state} {_fields(live, RADIO)}\n".encode()
        if line == "GET CHANNEL NOSCAN":
            return f"CHANNEL {_fields(live, ('MODE', 'TXMODE'))}\n".encode()
        return b"ERR UNKNOWN\n"


def _fields(live, names):
    return " ".join(f"{n}={live[n]}" for n in names)


def page(client, rid):
    """The page's form on radio `rid`, as an htmlq scope."""
    doc = parse(client.get(f"/stacks?dp=daemon&radio={rid}").get_data(as_text=True))
    return doc.within(doc.find("form", action=PATH)[0])


def form(client, rid, **changed):
    """Every field the form of `rid`'s page posts, with the `dp_<PARAM>` of `changed` typed over them."""
    doc = page(client, rid)
    names = [el["name"] for tag in ("input", "select") for el in doc.find(tag) if el["name"]]
    return {**{n: doc.field_default(n) or "" for n in names}, **{f"dp_{k}": v for k, v in changed.items()}}


def runs(monkeypatch, on):
    """`on`: {rid: client stack id} that runs there; a change of the dict counts at once."""
    monkeypatch.setattr(ControllerService, "lora_clients_on", lambda self, rid: [on[rid]] if on.get(rid) else [])
    monkeypatch.setattr(radio_start, "radio_clients", lambda svc, rid, sid: (
        [f"{on[rid]}@{rid}"] if on.get(rid) and on[rid] != sid else [], on.get(rid) == sid))
