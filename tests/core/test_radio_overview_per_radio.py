"""K8d item 3, DEC-W384bu/bv: radio_overview() is one entry per enabled radio of the hardware list (every entry has its
rid), each with its own daemon view, its own running/startable stacks and conflicts; a live daemon on a band without an
enabled radio is service.stray_daemons()'s, its card kept (W290)."""
import radios_fixture

from lhpc.core import instances, radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from seams import seed_installed

TWO_433 = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r3", "b", "uputronics", "433", ce="ce1"))
READY = b"STATUS RADIO=READY ID=%s BOUND=- TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"


def _svc(tmp_path, rows=TWO_433, replies=None, cmdlines=None):
    radios_fixture.write(tmp_path, rows)
    fake = FakeSystem(unix_replies=replies or {}, cmdlines_data=cmdlines or {})
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def test_one_entry_per_enabled_radio_each_with_its_own_daemon_view(tmp_path):
    # r1 and r3 on 433, only r1's daemon up: two entries, r1 ready and r3 offline, each read on its own socket.
    # red on 8289f771: one 433 entry whose daemon dict is the band's (no socket for two radios: unreachable)
    svc = _svc(tmp_path, replies={"/fake/state/loraham/loraconf-r1.sock": READY % b"r1"})
    got = [(e["rid"], e["name"], e["band"], e["daemon"]["ready"], e["daemon"]["state_label"]) for e in svc.radio_overview()]
    assert got == [("r1", "a", "433", True, "usable"), ("r3", "b", "433", False, "offline")]
    assert all(e["rid"] for e in svc.radio_overview()) and svc.stray_daemons() == []


def test_the_entries_keep_the_hardware_lists_order(tmp_path):
    """The cards follow the list, not the radio ids (red-before: r1, r3)."""
    assert [e["rid"] for e in _svc(tmp_path, rows=TWO_433[::-1]).radio_overview()] == ["r3", "r1"]


def test_a_stack_running_on_r1_is_startable_on_r3_of_the_same_band(tmp_path, monkeypatch):
    # kiss@r1 runs (its process, told as r1's): r1's card lists it running, r3's card offers it (one app stack per
    # RADIO, W286/W322). red on 8289f771: the band's one entry listed kiss running and offered it nowhere on 433
    svc = _svc(tmp_path, replies={"/fake/state/loraham/loraconf-r1.sock": READY % b"r1"},
               cmdlines={4242: ["loraham-kiss-tnc", "--config", "X"]})
    monkeypatch.setattr(instances, "instance_processes",
                        lambda s, table: [("kiss", "r1", "loraham-kiss-tnc", 4242)])
    entries = {e["rid"]: e for e in svc.radio_overview()}
    assert [(x["sid"], x["rid"]) for x in entries["r1"]["running"]] == [("kiss", "r1")], entries["r1"]["running"]
    assert "kiss" in [x["id"] for x in entries["r3"]["startable"]], entries["r3"]["startable"]
    assert "kiss" not in [x.get("sid", x["id"]) for x in entries["r3"]["running"]]


def test_a_stray_band_daemon_is_listed_by_stray_daemons_only(tmp_path, monkeypatch):
    # the list has r1 on 433 alone; a daemon still answers for 868 (no enabled radio there): no radio_overview entry
    # without a rid, one stray_daemons() row for 868 (its card and Stop stay, W290). The 868 view is faked through a
    # radio-named socket (conftest's band-socket guard: no band socket beside a hardware list).
    # red on 8289f771: the stray row was a radio_overview entry without a rid (stray_daemons did not exist)
    from lhpc.core import daemon_control
    rows = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"),)
    svc = _svc(tmp_path, rows, replies={"/fake/state/loraham/loraconf-r1.sock": READY % b"r1", "/fake/state/loraham/loraconf-r9.sock": READY % b"r9"})
    real = svc.daemon_view
    monkeypatch.setattr(svc, "daemon_view", lambda band, rid="": daemon_control.read_view(svc._system, "r9")
                        if band == "868" and not rid else real(band, rid))
    assert [e["rid"] for e in svc.radio_overview()] == ["r1"]
    strays = svc.stray_daemons()
    assert [(x["band"], x["daemon"]["reachable"]) for x in strays] == [("868", True)]
    assert set(strays[0]) == {"band", "daemon", "shared_with", "rflogs"}


def _band_row(**kw):
    row = {"band": "433", "stray": False, "radios": [{"rid": "r1"}, {"rid": "r3"}], "running": [], "startable": [],
           "interactive": [], "rflogs": [], "entries": {}, "installed_any": True,
           "daemon": {"process": "running", "process_up": True, "installed": True}}
    row.update(kw)
    return row


def test_g1_k8d3_b1_a_radios_card_carries_its_own_daemon_process_never_the_bands(tmp_path):
    # r1 and r3 on 433, only r1's daemon runs (--id r1): r3's card says stopped. red on 55fb6469: r3 carried the band's
    # aggregate process (running / process_up True) beside reachable False
    from lhpc.core import radio_start
    svc = _svc(tmp_path, replies={"/fake/state/loraham/loraconf-r1.sock": READY % b"r1"},
               cmdlines={100: ["loraham_daemon", "--radio", "433", "--id", "r1"]})
    e = _band_row()
    r1, r3 = (radio_start.overview_entry(svc, row, e) for row in TWO_433)
    assert (r1["daemon"]["process"], r1["daemon"]["process_up"]) == ("running", True)
    assert (r3["daemon"]["process"], r3["daemon"]["process_up"], r3["daemon"]["reachable"]) == ("stopped", False, False)


def test_g1_k8d3_n1_an_interactive_entry_without_a_radio_shows_only_where_it_can_run(tmp_path, monkeypatch):
    # an active interactive app no radio is told for (on_rids empty) shows on the cards of the radios able to run it
    # only; a rid-less live marker ("") shows on every card of the band. red on 55fb6469: on every card
    from lhpc.core import radio_start
    svc = _svc(tmp_path)
    monkeypatch.setattr(instances, "radios_able", lambda s, sid, band="": ["r1"])
    e = _band_row(interactive=[{"id": "chat", "on_rids": []}, {"id": "voice", "on_rids": [""]}])
    r1, r3 = (radio_start.overview_entry(svc, row, e) for row in TWO_433)
    assert [x["id"] for x in r1["interactive"]] == ["chat", "voice"]
    assert [x["id"] for x in r3["interactive"]] == ["voice"]


def test_g1_k8d3_n2_the_dashboard_builds_its_band_rows_once(tmp_path, monkeypatch, web):
    # one _band_entries pass serves the radio cards and the stray cards. red on 55fb6469: two passes per page
    calls = []
    real = ControllerService._band_entries
    monkeypatch.setattr(ControllerService, "_band_entries", lambda self: calls.append(1) or real(self))
    assert web().get("/").status_code == 200
    assert len(calls) == 1, calls


# A radio card's Start dropdown offers only the stacks installed on the box
def _installed(tmp_path, *sids, rows=(radios_fixture.R1,), git=False):
    radios_fixture.write(tmp_path, rows)
    fake = FakeSystem(paths=seed_installed(tmp_path, *sids, git=git))
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def _offered(svc, rid="r1"):
    return {x["id"] for x in next(e for e in svc.radio_overview() if e["rid"] == rid)["startable"]}


def test_a_radio_card_offers_only_installed_stacks(tmp_path):
    # red-before: r1 offered chat, graywolf, kiss, meshcom, meshtastic and voice on an empty box
    assert _offered(_installed(tmp_path, "chat", "graywolf")) == {"chat", "graywolf"}   # graywolf: its fetched build root


def test_a_binary_installed_stack_is_offered(tmp_path, monkeypatch, binary_receipt):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = _installed(tmp_path)
    binary_receipt(svc, "meshcom")                                   # installed from its artifact, no checkout
    assert svc.build_snapshot().stack("meshcom").components["meshcom-qemu"].source_state.value == "binary"
    assert _offered(svc) == {"meshcom"}


def test_a_stack_whose_probe_failed_is_offered(tmp_path):
    # a checkout whose git status does not read is `unknown`: shown, never hidden on a failed probe
    svc = _installed(tmp_path, "kiss", git=True)
    assert svc.build_snapshot().stack("kiss").components["loraham-kiss-tnc"].source_state.value == "unknown"
    assert _offered(svc) == {"kiss"}


def test_installed_any_tells_none_installed_from_none_startable(tmp_path):
    assert [e["installed_any"] for e in _installed(tmp_path / "empty").radio_overview()] == [False]
    assert [e["installed_any"] for e in _installed(tmp_path / "chat", "chat").radio_overview()] == [True]


def test_the_installed_check_reads_a_fetched_stack_once_per_overview(tmp_path, monkeypatch):
    # his "should not consume much runtime": the disk check of a fetched stack runs once per render, not per band
    svc = _installed(tmp_path, "graywolf", rows=radios_fixture.RADIOS)          # r1 on 433, r2 on 868: graywolf takes both
    calls, real = [], svc.fetched_artifacts_present
    monkeypatch.setattr(svc, "fetched_artifacts_present", lambda sid: calls.append(sid) or real(sid))
    assert [("graywolf" in {x["id"] for x in e["startable"]}) for e in svc.radio_overview()] == [True, True]
    assert calls.count("graywolf") == 1, calls

