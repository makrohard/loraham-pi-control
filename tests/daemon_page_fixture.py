"""The daemon's own radio settings page in web tests: a daemon per radio that keeps what it is sent (`LiveDaemon`), the page's
form as a browser posts it (`form`), a client stack that runs on a radio (`runs`), and all of it for one radio (`Box`)."""
import dataclasses

from htmlq import parse

from lhpc.core import radio_start, radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

PATH = "/stacks/daemon/daemon-params"
STATUS = ("TXMODE", "TXQUEUE", "CADMONITOR", "CADRSSI", "CADWAIT", "CADIDLE", "CADTXAFTERTIMEOUT",
          "TXRESULT", "GETRSSI", "CADPOLL")
RADIO = ("MODE", "FREQ", "SF", "BW", "CR", "PREAMBLE", "SYNC", "CRC", "LDRO", "POWER")
LIVE = {"TXMODE": "MANAGED", "TXQUEUE": "1", "CADMONITOR": "0", "CADRSSI": "-90", "CADWAIT": "1500", "CADIDLE": "250",
        "CADTXAFTERTIMEOUT": "0", "MODE": "LORA", "FREQ": "869.618", "SF": "8", "BW": "62.5", "CR": "8", "PREAMBLE": "16",
        "SYNC": "0x12", "CRC": "1", "LDRO": "0", "POWER": "14",
        "TXRESULT": "0", "GETRSSI": "0", "CADPOLL": "50"}
# The values a SET of MODE puts an 868 radio on (the daemon's daemon_band.cpp); in FSK all but
# FREQ and POWER have none at first. PREAMBLE and SYNC can be set there, a SET of LORA_ONLY gets OK and changes nothing.
LORA_ONLY = ("SF", "BW", "CR", "CRC", "LDRO")
START = {"MODE": "LORA", "FREQ": "869.525", "SF": "11", "BW": "250.0", "CR": "5", "PREAMBLE": "16", "SYNC": "0x2B", "CRC": "1",
         "LDRO": "AUTO", "POWER": "10"}
FSK = {**START, **dict.fromkeys((*LORA_ONLY, "PREAMBLE", "SYNC"), "-"), "MODE": "FSK"}


@dataclasses.dataclass
class LiveDaemon(FakeSystem):
    """`radios`: {rid: {PARAM: value}} of daemon 1.5.0; a SET changes them and is recorded in `sets` as (rid, "PARAM=value ...").
    `state`: the RADIO field, `radio_state` that of `GET RADIO` when it differs. `reports` False: a daemon before 1.5.0, which has no `GET RADIO`."""
    radios: dict = dataclasses.field(default_factory=dict)
    sets: list = dataclasses.field(default_factory=list)
    state: str = "READY"
    radio_state: str = ""
    reports: bool = True
    refuses: str = ""                       # a SET with this PARAM is refused
    silent: dict = dataclasses.field(default_factory=dict)       # {request: which one of it, from now, gets no answer}
    more: str = ""                          # further fields of STATUS
    cut: str = ""                           # STATUS ends before this text, without its line end

    def request(self, path, payload, timeout, max_bytes):
        rid, line = path.rpartition("-")[2].removesuffix(".sock"), payload.decode().strip()
        live = self.radios.get(rid)
        if live is None:
            raise ConnectionRefusedError(path)
        self.silent[line] = self.silent.get(line, 0) - 1
        if self.silent[line] == 0:
            raise TimeoutError(line)
        if line.startswith("SET "):
            sent = dict(token.split("=") for token in line[4:].split())
            if self.refuses in sent:
                return b"ERR BUSY\n"
            if "MODE" in sent:                                   # before the others of the line
                live.update(START if sent["MODE"] == "LORA" else FSK)
            live.update({n: v for n, v in sent.items() if live["MODE"] == "LORA" or n not in LORA_ONLY})
            self.sets.append((rid, line[4:]))
            return b"OK\n"
        if line == "GET STATUS":
            extra = " RADIOERR=0" if self.reports else ""
            status = f"STATUS ID={rid} BOUND=- RADIO={self.state}{extra} {self.more}{_fields(live, STATUS)}\n"
            return (status[:status.index(self.cut)] if self.cut else status).encode()
        if line == "GET RADIO" and self.reports:
            return f"RADIO RADIO={self.radio_state or self.state} {_fields(live, RADIO)}\n".encode()
        if line == "GET CHANNEL NOSCAN":
            return f"CHANNEL {_fields(live, ('MODE', 'TXMODE'))}\n".encode()
        return b"ERR UNKNOWN\n"


def _fields(live, names):
    return " ".join(f"{n}={live[n]}" for n in names)


def page(client, rid, url=""):
    """The page's form on radio `rid` (or at `url`, where an action returned to), as an htmlq scope."""
    return page_of(client.get(url or f"/stacks?dp=daemon&radio={rid}").get_data(as_text=True))


def page_of(text):
    doc = parse(text)
    return doc.within(doc.find("form", action=PATH)[0])


def form(client, rid, url="", **changed):
    """Every field the form of `rid`'s page posts, with the `dp_<PARAM>` of `changed` typed over them."""
    return form_of(page(client, rid, url), **changed)


def form_of(doc, **changed):
    names = [el["name"] for tag in ("input", "select") for el in doc.find(tag) if el["name"]]
    return {**{n: doc.field_default(n) or "" for n in names}, **{f"dp_{k}": v for k, v in changed.items()}}


def runs(monkeypatch, on):
    """`on`: {rid: client stack id} that runs there; a change of the dict counts at once."""
    monkeypatch.setattr(ControllerService, "lora_clients_on", lambda self, rid: [on[rid]] if on.get(rid) else [])
    monkeypatch.setattr(radio_start, "radio_clients", lambda svc, rid, sid: (
        [f"{on[rid]}@{rid}"] if on.get(rid) and on[rid] != sid else [], on.get(rid) == sid))


class Box:
    """The page of radio `rid` in a browser: `on[rid]` the stack that runs there, `row` the radio's saved values."""

    def __init__(self, client, token, daemon, on, root, rid="r5"):
        self.c, self.token, self.daemon, self.on, self.root, self.rid, self.url = client, token, daemon, on, root, rid, ""

    @property
    def live(self):
        return self.daemon.radios[self.rid]

    @property
    def row(self):
        return dict(next(r for r in radios.load(Paths(runtime_root=self.root)).radios if r.id == self.rid).dp)

    def form(self, **changed):
        """The form of the page opened now."""
        return form(self.c, self.rid, **changed)

    def again(self, **changed):
        """The form of the page the last action returned to."""
        return form_of(page_of(self.text), **changed)

    def reload(self, **changed):
        """The form of the last action's address, opened (again) now."""
        return form(self.c, self.rid, self.url, **changed)

    def post(self, action, fields, stack="daemon", meanwhile=None):
        """Posts the form to `action` ("" = Save) of `stack`; the (text, classes) of the result on the page it returns to: the
        text of all its lines, the classes of the first. `meanwhile()` happens before that page is opened."""
        return self._sent(f"/stacks/{stack}/daemon-params{action}", fields, meanwhile)

    def apply_one(self, name, fields):
        """Presses the Apply beside `name` with the form `fields`; as `post`."""
        return self._sent(f"/radio/{self.rid}/set/{name}", fields)

    def _sent(self, url, fields, meanwhile=None):
        r = self.c.post(url, data={**fields, "_csrf": self.token})
        assert r.status_code == 302 and "dp=daemon" in r.headers["Location"], r.headers.get("Location")
        self.url = r.headers["Location"]
        if meanwhile:
            meanwhile()
        self.text = self.c.get(self.url).get_data(as_text=True)
        lines = parse(self.text).find("p", class_="flash")
        return " ".join(line.text for line in lines), lines[0].classes

    def button(self, text):
        return next(b for b in page(self.c, self.rid).find("button") if b.text == text)
