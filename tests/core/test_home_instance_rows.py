"""A23 core part (with the web bundle B6): Home's instance rows carry configurable, writes_log and interfaces, each from
the instance's own endpoints and its own `<page>@<rid>` policy; "booting" is a badge only, links follow the listeners
(his Q-B2-5 rule). Through radio_start.running_instances, the band entries Home renders from, and the rendered Home
page for the band card (Home renders an instance row's state only; its links are the web bundle's)."""
import dataclasses
import posixpath
import shlex
import types

import pytest
import radios_fixture
from seams import entry_args, exe
from htmlq import parse

from lhpc.core import commands, instances, radio_start, radios, web_client
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.model import EndpointObservation, EndpointSpec, RunState
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult as CR, FakeSystem, Listener
from lhpc.core.services import ControllerService

ROWS = radios_fixture.RADIOS + (radios.Radio("r3", "rfm98 433", "ch341-rfm98pw-433", "433", usb_serial="CHE1W433"),
                                radios.Radio("r30", "rfm98 b", "ch341-rfm98pw-433", "433", usb_serial="CHE2W433"))
WEB = {"r1": 18083, "r3": 18349}
CONSOLE = {"r1": 12323, "r3": 12589}
LEGACY_QEMU = ["qemu-system-xtensa", "-nographic"]


def _svc(tmp_path, rids=("r1", "r3"), ports=None, legacy=False):
    radios_fixture.write(tmp_path, ROWS)
    paths = Paths(runtime_root=tmp_path)
    plain = ControllerService(system=FakeSystem().system, paths=paths)
    comp = plain.stack("meshcom").component("meshcom-qemu")
    table = {}
    for n, rid in enumerate(rids):
        opt, val = instances._token(plain, comp, commands.Instance(rid, band="433"), "433")
        table[1000 + n] = [comp.process.exec_name, opt, val]
    if legacy:
        table[2000] = LEGACY_QEMU
    ports = [p for r in rids for p in (WEB[r], CONSOLE[r])] if ports is None else ports
    fake = FakeSystem(cmdlines_data=table, listeners=[Listener("ipv4", "127.0.0.1", p, p) for p in ports])
    return ControllerService(system=fake.system, paths=paths)


def _rows(svc):
    live = {c: cs for ss in svc.build_snapshot().stacks for c, cs in ss.components.items()}
    return {e["rid"]: next(r for r in e["components"] if r["id"] == "meshcom-qemu")
            for e in radio_start.running_instances(svc, "433", live) if e["sid"] == "meshcom"}


def _shown_argv(svc, comp, rid):
    """The argv of `comp`'s own process, from the command LHPC shows for radio `rid`: `cd ... && [wrapper] program args; stty ...`."""
    words = shlex.split(radio_start.commands_by_radio(svc, comp, [rid])[rid].split(" && ")[1].split(";")[0])
    return words[next(i for i, w in enumerate(words) if posixpath.basename(w) == comp.process.exec_name):]


def test_an_interactive_program_open_by_its_shown_command_runs_on_its_own_radio_only(tmp_path):
    # LHPC only shows an interactive program's command, so nothing but its argv tells Home its radio. Red before: NomadNet
    # was on no radio (its row beside a running node read "stopped"), Voice's terminal program on every 433 one.
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    paths = Paths(runtime_root=tmp_path)
    plain, seen = ControllerService(system=FakeSystem().system, paths=paths), set()
    for stk, comp in ((s, c) for s in plain.stacks() for c in s.components if c.interactive and c.process is not None):
        for inst in commands.stack_instances(stk, paths):
            svc = ControllerService(system=FakeSystem(cmdlines_data={700: _shown_argv(plain, comp, inst.rid)}).system, paths=paths)
            live = {c: cs for ss in svc.build_snapshot().stacks for c, cs in ss.components.items()}
            up = [(e["id"], r["id"]) for band in ("433", "868") for e in radio_start.running_instances(svc, band, live)
                  for r in e["components"] if r["state"] == "running"]
            assert up == [(f"{stk.id}@{inst.rid}", comp.id)], (comp.id, inst.rid, up)
            users = {r.id: radio_start._radio_users(svc, r) for r in radios_fixture.BOX_H}
            assert {rid: u for rid, u in users.items() if u} == {inst.rid: [f"{stk.id}@{inst.rid}"]}, (comp.id, users)
            seen.add(comp.id)
    every = {c.id for s in plain.stacks() for c in s.components if c.interactive}
    assert every - seen == {"meshtastic-cli"}             # a help command that ends at once: no process entry


def _web(row):
    return [i for i in row["interfaces"] if i["is_web"]]


def _proxy(svc, page, port):
    r = svc.stack_web_configure(page, mode="local", port=port, scheme="http", access_mode="no-auth")
    assert r.ok, (r.summary, r.details)


def _booting(monkeypatch, *rids):
    """Live detached post runners of meshcom-qemu, one per rid in `rids` ("" = a runner without a radio)."""
    real = Lifecycle.owned_records

    def owned_records(self, comp_id, band=None, role="", rid=None):
        if role == "post" and comp_id == "meshcom-qemu":
            return [{"pid": 3000 + n, "rid": r} if r else {"pid": 3000 + n} for n, r in enumerate(rids)]
        return real(self, comp_id, band, role, rid)
    monkeypatch.setattr(Lifecycle, "owned_records", owned_records)
    monkeypatch.setattr(Lifecycle, "_original_ceased", lambda self, rec: False)


def test_each_instance_row_links_its_own_web_ui(tmp_path):
    # red-before (b3fc6e60): the rows carry no interfaces/configurable/writes_log (KeyError)
    rows = _rows(_svc(tmp_path))
    assert [i["address"] for i in _web(rows["r1"])] == ["127.0.0.1:18083"]
    assert [i["address"] for i in _web(rows["r3"])] == ["127.0.0.1:18349"]
    assert rows["r3"]["configurable"] is True and rows["r3"]["writes_log"] is True


def test_the_link_kinds_are_the_band_entrys(tmp_path):
    svc = _svc(tmp_path)
    band = next(r for e in svc._band_entries() if "meshcom" in e.get("entries", {})
                for r in e["entries"]["meshcom"]["components"] if r["id"] == "meshcom-qemu")
    row = _rows(svc)["r3"]
    assert (row["configurable"], row["writes_log"]) == (band["configurable"], band["writes_log"])


def test_each_instance_uses_its_own_page_policy(tmp_path):
    svc = _svc(tmp_path)
    _proxy(svc, "meshcom@r3", 8470)
    rows = _rows(svc)
    (r3,), (r1,) = _web(rows["r3"]), _web(rows["r1"])
    assert (r3["proxy_port"], r3["pending"]) == (8470, True)                # r3's proxy, not yet applied
    assert (r1["proxy_port"], r1["link"]) == (0, "http://127.0.0.1:18083")  # r1 a direct listener


def test_the_page_is_exactly_the_instances_never_a_prefix(tmp_path):
    svc = _svc(tmp_path)
    _proxy(svc, "meshcom@r30", 8471)                                       # r30's page proxied, r3's not
    (r3,) = _web(_rows(svc)["r3"])
    assert (r3["proxy_port"], r3["link"]) == (0, "http://127.0.0.1:18349")


def test_an_unclaimed_process_does_not_add_other_addresses_to_a_row(tmp_path):
    # G1-B1-PLAN-RE2 BLOCKING 2: the snapshot's status of meshcom-qemu also holds the template's 18083 (a legacy qemu);
    # r3's row lists r3's own address only
    rows = _rows(_svc(tmp_path, rids=("r3",), ports=(18349, 12589, 18083, 12323), legacy=True))
    assert [i["address"] for i in rows["r3"]["interfaces"]] == ["127.0.0.1:18349"]


def test_a_booting_instance_shows_the_badge_and_its_link(tmp_path, monkeypatch):
    # his Q-B2-5 rule; the web contract's NOTE D as changed: r3 booting, its web listener up -> "booting" + its link
    _booting(monkeypatch, "r3")
    rows = _rows(_svc(tmp_path))
    assert rows["r3"]["state"] == "booting" and [i["address"] for i in _web(rows["r3"])] == ["127.0.0.1:18349"]
    assert rows["r1"]["state"] == "running" and [i["address"] for i in _web(rows["r1"])] == ["127.0.0.1:18083"]


def test_a_booting_instance_without_its_listener_has_no_link(tmp_path, monkeypatch):
    _booting(monkeypatch, "r3")
    rows = _rows(_svc(tmp_path, ports=(18083, 12323, 12589)))
    assert rows["r3"]["state"] == "booting" and _web(rows["r3"]) == []


def test_a_runner_without_a_radio_counts_for_every_instance(tmp_path, monkeypatch):
    _booting(monkeypatch, "")
    rows = _rows(_svc(tmp_path))
    assert rows["r1"]["state"] == rows["r3"]["state"] == "booting"


def test_no_runner_no_badge(tmp_path, monkeypatch):
    _booting(monkeypatch)
    assert {r: row["state"] for r, row in _rows(_svc(tmp_path)).items()} == {"r1": "running", "r3": "running"}


def test_the_band_card_shows_booting_and_the_link(tmp_path, monkeypatch):
    # red-before (b3fc6e60): a booting band row had interfaces = [] (service_lifecycle_ops.py:2982)
    _booting(monkeypatch, "r3")
    svc = _svc(tmp_path)
    row = next(r for e in svc._band_entries() if "meshcom" in e.get("entries", {})
               for r in e["entries"]["meshcom"]["components"] if r["id"] == "meshcom-qemu")
    assert row["state"] == "booting" and any(i["is_web"] for i in row["interfaces"])


def test_home_renders_a_booting_band_card_with_its_web_link(tmp_path, monkeypatch, web):
    # red-before (085034cf): the booting band card rendered no link (G1-B1A-CODE N1, through GET /)
    _booting(monkeypatch, "")
    svc = _svc(tmp_path, rids=(), ports=(18083, 12323), legacy=True)            # an unclaimed MeshCom: the band card
    r = web(service_factory=lambda: svc).get("/", headers={"Host": "localhost:8443"})
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    cards = [doc.within(d) for d in doc.find("details", class_="runstack")
             if doc.within(d).find("summary", **{"data-stack": "meshcom"})]
    assert len(cards) == 3                                                       # each 433 radio's card: r1, r3, r30
    for card in cards:
        assert card.find("span", class_="badge-booting")
        assert [a["href"] for a in card.find("a", class_="webpill")] == ["http://127.0.0.1:18083"]


def test_without_its_own_page_an_instance_never_takes_a_longer_rids(tmp_path):
    # G1-B1A-CODE N2: meshcom@r3's page absent (r3 disabled), meshcom@r30's proxied -> no proxied page for r3
    svc = _svc(tmp_path)
    _proxy(svc, "meshcom@r30", 8471)
    cs = next(ss.components["meshcom-qemu"] for ss in svc.build_snapshot().stacks if "meshcom-qemu" in ss.components)
    radios_fixture.write(tmp_path, tuple(dataclasses.replace(r, enabled=False) if r.id == "r3" else r for r in ROWS))
    assert "meshcom@r3" not in [p.page_id for p in svc.stack_web_pages("meshcom")]
    web_itfs = [i for i in svc._client_interfaces(cs, "meshcom", rid="r3") if i["is_web"]]
    assert web_itfs and all(i["proxy_port"] == 0 for i in web_itfs), web_itfs


# --- K1 (U2): a row per component of a running instance, stopped ones too; the state is process membership ---------

R4 = radios.Radio("r4", "stick", "meshstick-1262", "868", usb_serial="MS123456")
MC_NODE = {"r2": 5133, "r4": 5399}                  # meshcore-node's own TCP port per instance
MC_WEB = {"r2": 8921, "r4": 9187}                   # meshcore-webui's own port per instance
K1_KEYS = {"id", "name", "kind", "optional", "state", "note", "configurable", "writes_log", "interfaces", "runnable",
           "interactive", "commands", "blocker", "has_password", "version"}


def _git(plain, versions):
    """FakeSystem `paths` + `commands` for checkouts at their pins: {component id: its `git describe` answer}."""
    paths, cmds = set(), {}
    for comp in (c for st in plain.stacks() for c in st.components if c.id in versions):
        src = str(plain._paths.resolve_source(comp.source.path))
        paths |= {src, src + "/.git"}
        cmds[("git", "-C", src, "status", "--porcelain=v2", "--branch", "--untracked-files=no")] = \
            CR(0, f"# branch.oid {comp.source.pin_commit}\n# branch.head main\n", "")
        cmds[("git", "-C", src, "describe", "--tags", "--always")] = CR(0, versions[comp.id] + "\n", "")
    return {"paths": paths, "commands": cmds}


def _mc(tmp_path, running, ports=(), git=None):
    """meshcore on r2 and r4 (868): `running` {rid: the component ids that run as that instance, each by its own argv
    token}; `ports`: the 127.0.0.1 listeners that are up; `git`: checkouts at their pins (`_git`)."""
    radios_fixture.write(tmp_path, (radios_fixture.R2_868, R4))
    paths = Paths(runtime_root=tmp_path)
    plain = ControllerService(system=FakeSystem().system, paths=paths)
    table = {}
    for rid, comps in running.items():
        inst = instances.parse_target(plain, f"meshcore@{rid}", "start")[1]
        for cid in comps:
            spec = plain.stack("meshcore").component(cid).process
            opt, val = instances._token(plain, plain.stack("meshcore").component(cid), inst, "868")
            table[700 + len(table)] = [exe(spec, spec.exec_name), *entry_args(spec), *[a for a in spec.all_args if a != opt], opt, val]
    fake = FakeSystem(cmdlines_data=table, listeners=[Listener("ipv4", "127.0.0.1", p, p) for p in ports],
                      **_git(plain, git or {}))
    return ControllerService(system=fake.system, paths=paths)


def _mc_rows(svc):
    """{rid: {component id: row}} of Home's meshcore instance entries on 868."""
    live = {c: cs for ss in svc.build_snapshot().stacks for c, cs in ss.components.items()}
    return {e["rid"]: {r["id"]: r for r in e["components"]}
            for e in radio_start.running_instances(svc, "868", live) if e["sid"] == "meshcore"}


def test_a_stopped_part_of_a_running_instance_is_its_own_row_with_every_key(tmp_path):
    # red-before (6b82239a): meshcore@r4 runs node + gps; its web UI had no row (radio_start.py:1221 skipped it)
    rows = _mc_rows(_mc(tmp_path, {"r4": ["meshcore-node", "meshcore-gps"]}, ports=[MC_NODE["r4"]]))["r4"]
    stack = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).stack("meshcore")
    assert list(rows) == [c.id for c in stack.components]                 # every part, in the stack's order
    assert all(set(r) == K1_KEYS for r in rows.values()), {c: sorted(r) for c, r in rows.items()}
    web = rows["meshcore-webui"]
    assert (web["state"], web["interfaces"], web["note"]) == ("stopped", [], "")
    assert web["runnable"] and web["optional"] and web["configurable"] and web["writes_log"]
    assert (rows["meshcore-node"]["state"], rows["meshcore-gps"]["state"]) == ("running", "running")
    assert list(rows["meshcore-cli"]["commands"]) == ["r4"]               # this radio's command only
    assert rows["openhop-repeater-src"]["runnable"] is False              # a library: a row, never a Run


def test_each_radios_rows_read_its_own_processes_and_endpoints(tmp_path):
    # N1 / G2-N1: r2 runs node + web UI + gps with its listeners up; r4 runs its node only, its listener absent. r4's
    # web UI and gps read stopped (never r2's live state), r4's node degraded on r4's own address.
    svc = _mc(tmp_path, {"r2": ["meshcore-node", "meshcore-webui", "meshcore-gps"], "r4": ["meshcore-node"]},
              ports=[MC_NODE["r2"], MC_WEB["r2"]])
    rows = _mc_rows(svc)
    state = {rid: {c: r["state"] for c, r in rows[rid].items() if c != "openhop-repeater-src"} for rid in rows}
    assert state == {"r2": {"meshcore-gps": "running", "meshcore-node": "running", "meshcore-webui": "running",
                            "meshcore-cli": "stopped"},
                     "r4": {"meshcore-gps": "stopped", "meshcore-node": "degraded", "meshcore-webui": "stopped",
                            "meshcore-cli": "stopped"}}
    assert rows["r2"]["meshcore-node"]["note"] == ""
    assert f"127.0.0.1:{MC_NODE['r4']}" in rows["r4"]["meshcore-node"]["note"]
    assert [i["address"] for i in rows["r2"]["meshcore-node"]["interfaces"]] == [f"127.0.0.1:{MC_NODE['r2']}"]
    assert [i["address"] for i in rows["r2"]["meshcore-webui"]["interfaces"]] == [f"127.0.0.1:{MC_WEB['r2']}"]
    assert rows["r4"]["meshcore-node"]["interfaces"] == rows["r4"]["meshcore-webui"]["interfaces"] == []


def test_an_instance_that_runs_no_part_is_on_no_card(tmp_path):
    # a pin (green before): both copies are listed; only the one with a running part has an entry
    assert list(_mc_rows(_mc(tmp_path, {"r2": ["meshcore-gps"]}))) == ["r2"]
    assert _mc_rows(_mc(tmp_path, {})) == {}


def test_the_instance_rows_and_the_band_rows_are_one_schema(tmp_path):
    # E3-4: one builder for both; red-before (6b82239a): the instance rows lacked runnable/interactive/commands/blocker
    svc = _svc(tmp_path, rids=("r3",), legacy=True)                     # meshcom@r3 + an unclaimed (band) qemu
    band = [r for e in svc._band_entries() if "meshcom" in e.get("entries", {})
            for r in e["entries"]["meshcom"]["components"]]
    inst = [r for e in radio_start.running_instances(
        svc, "433", {c: cs for ss in svc.build_snapshot().stacks for c, cs in ss.components.items()})
        if e["sid"] == "meshcom" for r in e["components"]]
    assert band and inst and all(set(r) == K1_KEYS for r in band + inst)
    pick = ("id", "name", "optional", "runnable", "interactive", "configurable", "writes_log", "blocker")
    assert [{k: r[k] for k in pick} for r in inst] == [{k: r[k] for k in pick} for r in band]


# --- E3-2: the card's proxied web link names the proxy's EFFECTIVE listener, never the desired port ----------------

def _seed_applied(svc, page, port):
    """The last Apply's snapshot: `page`'s proxy as nginx serves it now (local, http, no auth, on 127.0.0.1:port)."""
    from lhpc.core import webserver
    webserver.write_evidence(svc._paths, {"applied_snapshot": {
        "console": {"bind": "127.0.0.1", "port": 8443},
        "proxies": [{"stack_id": page, "bind": "127.0.0.1", "port": port, "mode": "local", "scheme": "http",
                     "access_mode": "no-auth"}]}})


def test_an_unapplied_port_move_links_the_port_that_answers(tmp_path):
    # red-before (6b82239a): the link took the saved 9000 (nothing listens there): "proxy not active — Apply", no URL
    svc = _svc(tmp_path, ports=[18083, 12323, 18349, 12589, 8845])
    _proxy(svc, "meshcom@r3", 9000)                                       # saved, never applied
    _seed_applied(svc, "meshcom@r3", 8845)                                # nginx still serves 8845
    (r3,) = _web(_rows(svc)["r3"])
    assert (r3["proxy_port"], r3["proxy_scope"], r3["link"], r3["pending"]) == (
        8845, "loopback", "http://127.0.0.1:8845/", True)
    assert svc.config().stackweb["meshcom@r3"].port == 9000               # the desired config stays, for editing
    (r1,) = _web(_rows(svc)["r1"])
    assert (r1["proxy_port"], r1["link"]) == (0, "http://127.0.0.1:18083")


def test_a_saved_disable_keeps_the_live_proxy_link_until_apply(tmp_path):
    # red-before (6b82239a): a saved Disable dropped the proxy at once: the direct upstream link, nothing pending
    svc = _svc(tmp_path, ports=[18083, 12323, 18349, 12589, 8845])
    _proxy(svc, "meshcom@r3", 8845)
    _seed_applied(svc, "meshcom@r3", 8845)
    assert svc.stack_web_configure("meshcom@r3", port=0, confirm=True).ok    # Disable, no Apply
    (r3,) = _web(_rows(svc)["r3"])
    assert (r3["proxy_port"], r3["link"], r3["pending"]) == (8845, "http://127.0.0.1:8845/", True)


def test_an_applied_proxy_reads_in_sync(tmp_path):
    # the other side (a pin): applied on the saved port -> that port, nothing pending
    svc = _svc(tmp_path, ports=[18083, 12323, 18349, 12589, 8845])
    _proxy(svc, "meshcom@r3", 8845)
    _seed_applied(svc, "meshcom@r3", 8845)
    (r3,) = _web(_rows(svc)["r3"])
    assert (r3["proxy_port"], r3["link"], r3["pending"]) == (8845, "http://127.0.0.1:8845/", False)


# --- B11: a missing listener reads "starting" in the first minute after a launch; a row's flip reloads Home ----------

def _launched(monkeypatch, clock, comp, ages):
    """Main launch records of `comp`, one per rid of `ages` ({rid: seconds old}; "" = a record without a radio), with
    the real rid filter (lifecycle owned_records); radio_start's clock is `clock`."""
    recs = [{"component": comp, "rid": rid, "pid": 4000 + n, "launched_at": int(clock.time() - age)}
            for n, (rid, age) in enumerate(ages.items())]
    real = Lifecycle.owned_records

    def owned_records(self, comp_id, band=None, role="", rid=None):
        if role == "" and comp_id == comp:
            return [r for r in recs if rid is None or r["rid"] == rid]
        return real(self, comp_id, band, role, rid)
    monkeypatch.setattr(Lifecycle, "owned_records", owned_records)
    monkeypatch.setattr(radio_start, "time", types.SimpleNamespace(time=clock.time))


def _node_r4(tmp_path, monkeypatch, fake_clock, ages, up=False, more=()):
    """meshcore@r4 runs its node (+ `more` running instances), its listener up or absent; node launch records `ages`;
    r4's node row state."""
    _launched(monkeypatch, fake_clock, "meshcore-node", ages)
    running = {"r4": ["meshcore-node"], **{rid: ["meshcore-node"] for rid in more}}
    return _mc_rows(_mc(tmp_path, running, ports=[MC_NODE["r4"]] if up else []))["r4"]["meshcore-node"]["state"]


def test_a_missing_listener_reads_starting_in_the_first_minute(tmp_path, monkeypatch, fake_clock):
    # red-before (ba16e5fd): "degraded" (the case: meshcore-webui's listener came up 47 s after its spawn)
    assert _node_r4(tmp_path, monkeypatch, fake_clock, {"r4": 30}) == "starting"


def test_after_the_first_minute_a_missing_listener_reads_degraded(tmp_path, monkeypatch, fake_clock):
    assert _node_r4(tmp_path, monkeypatch, fake_clock, {"r4": 61}) == "degraded"                      # a pin


def test_without_a_launch_record_a_missing_listener_reads_degraded(tmp_path, monkeypatch, fake_clock):
    assert _node_r4(tmp_path, monkeypatch, fake_clock, {}) == "degraded"                              # a pin


def test_a_quick_start_reads_running_at_once(tmp_path, monkeypatch, fake_clock):
    assert _node_r4(tmp_path, monkeypatch, fake_clock, {"r4": 30}, up=True) == "running"             # a pin


def test_another_radios_launch_does_not_make_this_row_starting(tmp_path, monkeypatch, fake_clock):
    # a pin: r2's fresh launch record, none on r4 -> r4's node stays degraded
    assert _node_r4(tmp_path, monkeypatch, fake_clock, {"r2": 30}, more=("r2",)) == "degraded"


def _band_webui(tmp_path, monkeypatch, fake_clock, ages, up=False):
    """An unclaimed MeshCore node + web UI (no instance token: Home's band cards, no instance row; the node, a band
    part, puts the stack on the cards; the web UI is optional, not interactive), the web UI's template listener up or
    absent; the web UI's launch records `ages`."""
    _launched(monkeypatch, fake_clock, "meshcore-webui", ages)
    radios_fixture.write(tmp_path, (radios_fixture.R2_868, R4))
    paths = Paths(runtime_root=tmp_path)
    stack = ControllerService(system=FakeSystem().system, paths=paths).stack("meshcore")
    specs = [stack.component(cid).process for cid in ("meshcore-node", "meshcore-webui")]
    fake = FakeSystem(cmdlines_data={700 + n: [exe(sp, sp.exec_name), *entry_args(sp), *sp.all_args] for n, sp in enumerate(specs)},
                      listeners=[Listener("ipv4", "127.0.0.1", 8788, 8788)] if up else [])
    return ControllerService(system=fake.system, paths=paths)


def _band_row(svc):
    return next(r for e in svc._band_entries() if "meshcore" in e.get("entries", {})
                for r in e["entries"]["meshcore"]["components"] if r["id"] == "meshcore-webui")


def test_the_band_card_reads_starting_in_the_first_minute(tmp_path, monkeypatch, fake_clock):
    # red-before (ba16e5fd): "degraded"
    assert _band_row(_band_webui(tmp_path, monkeypatch, fake_clock, {"": 30}))["state"] == "starting"


def test_a_missing_unix_socket_is_never_starting(tmp_path, monkeypatch, fake_clock):
    # a pin of the new helper: only absent TCP listeners make a fresh start read "starting"
    svc = _band_webui(tmp_path, monkeypatch, fake_clock, {"": 30})
    comp = svc.stack("meshcore").component("meshcore-webui")
    gone = [EndpointObservation(EndpointSpec("unix", "/run/x.sock", role="provider"), present=False)]
    assert radio_start.shown_state(svc, comp, RunState.DEGRADED, gone) == "degraded"


def test_the_dash_signature_follows_a_rows_shown_state(tmp_path, monkeypatch, fake_clock):
    # red-before (ba16e5fd): equal signatures in each pair, so Home kept "degraded" until a manual reload
    absent = _mc(tmp_path, {"r4": ["meshcore-node"]}).dash_signature()
    up = _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]]).dash_signature()
    assert absent != up                                                          # degraded -> running
    assert absent == _mc(tmp_path, {"r4": ["meshcore-node"]}).dash_signature()  # nothing changed: equal (a pin)
    _launched(monkeypatch, fake_clock, "meshcore-node", {"r4": 30})
    starting = _mc(tmp_path, {"r4": ["meshcore-node"]}).dash_signature()
    fake_clock.advance(31)
    assert starting != _mc(tmp_path, {"r4": ["meshcore-node"]}).dash_signature()  # starting -> degraded at 60 s


@pytest.mark.parametrize("case", ["port", "booting"])
def test_an_app_that_comes_up_after_the_cards_were_read_reloads_home(tmp_path, monkeypatch, web, case):
    # The page's signature is read before its cards, so a card that still shows the old state leaves a signature the
    # next poll differs from. red-before (a8aaf3777): equal, so the card kept the old state until a manual reload.
    # "port": r4's port comes up while r2 still starts; "booting": the post-start runner ends.
    run, up, done = {"r2": ["meshcore-node"], "r4": ["meshcore-node"]}, [], []
    real = ControllerService.radio_overview

    def cards(self, *a, **k):
        out = real(self, *a, **k)
        done.append(1)
        if case == "port":
            up.append(MC_NODE["r4"])
            self._system = _mc(tmp_path, run, ports=up)._system
        return out
    monkeypatch.setattr(ControllerService, "radio_overview", cards)
    monkeypatch.setattr(ControllerService, "_component_booting",
                        lambda self, cid, rid=None: case == "booting" and not done and cid == "meshcore-node" and rid in (None, "r4"))
    c = web(service_factory=lambda: _mc(tmp_path, run, ports=up))
    grid = next(d for d in parse(c.get("/").get_data(as_text=True)).find("div") if d.has_attr("data-dash-sig"))
    assert done and ("booting" if case == "booting" else "degraded") in grid.text              # read before the change
    assert grid["data-dash-sig"] != c.get("/api/dash-signature").get_json()["sig"]


def test_an_instance_rows_flip_alone_changes_the_dash_signature(tmp_path):
    # red-before (ba16e5fd): equal; r2's node stays degraded throughout, only r4's instance row flips
    run = {"r2": ["meshcore-node"], "r4": ["meshcore-node"]}
    assert _mc(tmp_path, run).dash_signature() != _mc(tmp_path, run, ports=[MC_NODE["r4"]]).dash_signature()


def test_a_part_stopping_on_one_instance_alone_changes_the_dash_signature(tmp_path):
    # red-before (e372abac): equal; r2's web UI stays degraded (its listener absent), so the stack's aggregate and the
    # running instances do not change when r4's web UI stops (its row: running -> stopped)
    both = {"r2": ["meshcore-node", "meshcore-webui"], "r4": ["meshcore-node", "meshcore-webui"]}
    ports = [MC_NODE["r2"], MC_NODE["r4"], MC_WEB["r4"]]
    before = _mc(tmp_path, both, ports=ports).dash_signature()
    after = _mc(tmp_path, {**both, "r4": ["meshcore-node"]}, ports=ports[:2]).dash_signature()
    assert before != after


def test_a_band_rows_flip_alone_changes_the_dash_signature(tmp_path, monkeypatch, fake_clock):
    # red-before (ba16e5fd): equal; a band-card part with no instance row turns from degraded to running
    degraded = _band_webui(tmp_path, monkeypatch, fake_clock, {}).dash_signature()
    assert degraded != _band_webui(tmp_path, monkeypatch, fake_clock, {}, up=True).dash_signature()


def test_a_band_rows_starting_to_degraded_changes_the_dash_signature(tmp_path, monkeypatch, fake_clock):
    # a pin of the band rows' shown state in the signature: starting -> degraded at 60 s changes it
    svc = _band_webui(tmp_path, monkeypatch, fake_clock, {"": 30})
    starting = svc.dash_signature()
    fake_clock.advance(31)
    assert starting != svc.dash_signature()


def _row_scopes(doc, target):
    """Each rendered component row (li.crow) whose action forms name `target`."""
    return [doc.within(li) for li in doc.find("li", class_="crow")
            if doc.within(li).find("input", name="target", value=target)]


def _ops(scope):
    return sorted(i["value"] for i in scope.find("input", name="op"))


def _home(web, svc):
    r = web(service_factory=lambda: svc).get("/", headers={"Host": "localhost:8443"})
    assert r.status_code == 200
    return parse(r.get_data(as_text=True))


def test_home_renders_a_starting_radio_card_row_with_its_stop(tmp_path, monkeypatch, fake_clock, web):
    # red-before (ba16e5fd): badge-degraded; a starting row keeps its Stop and offers no Run beside it
    _launched(monkeypatch, fake_clock, "meshcore-webui", {"r4": 30})
    svc = _mc(tmp_path, {"r4": ["meshcore-node", "meshcore-webui"]}, ports=[MC_NODE["r4"]])
    (row,) = _row_scopes(_home(web, svc), "meshcore-webui@r4")
    assert row.find("span", class_="badge-starting") and _ops(row) == ["stop"]


def test_home_renders_a_starting_band_row_with_its_stop(tmp_path, monkeypatch, fake_clock, web):
    # red-before (ba16e5fd): badge-degraded
    doc = _home(web, _band_webui(tmp_path, monkeypatch, fake_clock, {"": 30}))
    rows = [doc.within(li) for li in doc.find("li", class_="crow") if doc.within(li).find("span", class_="badge-starting")]
    assert rows and all(_ops(r) == ["stop"] for r in rows)


def test_home_renders_a_booting_band_row_with_its_stop(tmp_path, monkeypatch, fake_clock, web):
    # red-before (ba16e5fd): no Stop (the band card's Stop states lacked 'booting'); like a booting radio-card row
    svc = _band_webui(tmp_path, monkeypatch, fake_clock, {}, up=True)
    monkeypatch.setattr(type(svc), "_component_booting", lambda self, cid, rid=None: cid == "meshcore-webui")
    doc = _home(web, svc)
    booting = [li for li in doc.find("li", class_="crow") if doc.within(li).find("span", class_="badge-booting")]
    assert booting and all(_ops(doc.within(li)) == ["stop"] for li in booting)


# B12: a row with nothing else to show when opened shows the part's installed version (`row["version"]`, span.cver).
def _band(tmp_path, sid, running, git=None):
    """`running` parts of stack `sid` up unclaimed (no instance token: Home's band entries) with r2 + r4 (868);
    `git`: checkouts at their pins (`_git`)."""
    radios_fixture.write(tmp_path, (radios_fixture.R2_868, R4))
    paths = Paths(runtime_root=tmp_path)
    plain = ControllerService(system=FakeSystem().system, paths=paths)
    specs = [plain.stack(sid).component(cid).process for cid in running]
    fake = FakeSystem(cmdlines_data={700 + n: [exe(sp, sp.exec_name), *entry_args(sp), *sp.all_args] for n, sp in enumerate(specs)},
                      **_git(plain, git or {}))
    return ControllerService(system=fake.system, paths=paths)


def _band_versions(svc, sid):
    """{component id: its row's version} of stack `sid`'s band entry."""
    return {r["id"]: r.get("version") for e in svc._band_entries() if sid in e.get("entries", {})
            for r in e["entries"][sid]["components"]}


def _rows_of(doc, cid):
    """Each rendered row (li.crow) of component `cid` (its box id `cbox-<key>-<entry>-<cid>`)."""
    return [doc.within(li) for li in doc.find("li", class_="crow")
            if doc.within(li).find("details", class_="cbox")[0]["id"].endswith("-" + cid)]


def _cver(scope):
    return [s.text for s in scope.find("span", class_="cver")]


MC_LIB = "openhop-repeater-src"           # a library row: no config, logs, password, endpoint or action


def test_an_instances_library_row_carries_its_installed_version(tmp_path):
    # red-before (ae724fa5): no "version" in the row
    svc = _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]], git={MC_LIB: "v1.1.4-test"})
    assert _mc_rows(svc)["r4"][MC_LIB].get("version") == "v1.1.4-test"


def test_a_band_entrys_library_row_carries_its_installed_version(tmp_path):
    # red-before (ae724fa5): no "version" in the row
    svc = _band(tmp_path, "meshcore", ["meshcore-node"], git={MC_LIB: "v1.1.4-test"})
    assert _band_versions(svc, "meshcore")[MC_LIB] == "v1.1.4-test"


def test_the_web_clients_row_carries_its_recorded_version(tmp_path):
    # red-before (ae724fa5): no "version" in the row; the web client has no checkout, its install record has the version
    svc = _band(tmp_path, "meshtastic", ["meshtastic"])
    assert _band_versions(svc, "meshtastic")[web_client.COMPONENT] == ""          # no record: no version
    web_client.write_provenance(svc._paths, {"web_version": "v2.6.7-test"})
    assert _band_versions(svc, "meshtastic")[web_client.COMPONENT] == "v2.6.7-test"


def test_a_binary_installs_library_row_carries_its_pin_tag(tmp_path, monkeypatch, binary_receipt):
    # red-before (ae724fa5): no "version" in the row. The daemon stack has no band: its rows are on the instance entry.
    radios_fixture.write(tmp_path, (radios_fixture.R2_868, R4))
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    pins, tag = dict(svc._binary_pins("daemon")), svc.stack("daemon").component("radiolib").source.pin_tag

    def versions(commits):
        binary_receipt(svc, commits=commits)
        live = {c: cs for ss in svc.build_snapshot().stacks for c, cs in ss.components.items()}
        (entry,) = [e for e in radio_start.running_instances(svc, "868", live, procs=[("daemon", "r4", "loraham-daemon", 700)])
                    if e["sid"] == "daemon"]
        return {r["id"]: r.get("version") for r in entry["components"]}

    at_pin = versions(pins)
    assert tag and at_pin["radiolib"] == tag            # built from this lhpc's pin: its tag, not the file's binary@<hash>
    assert at_pin["libch341"] == ""                     # at its pin, but no tag: no version number known
    assert versions({**pins, "radiolib": "f" * 40})["radiolib"] == ""         # built from another commit


def test_home_shows_the_version_in_a_row_with_nothing_else(tmp_path, web):
    # red-before (ae724fa5): no span.cver
    rows = _rows_of(_home(web, _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]], git={MC_LIB: "v1.1.4-test"})), MC_LIB)
    assert rows and all(_cver(r) == ["version v1.1.4-test"] for r in rows)


def test_home_never_adds_the_version_to_a_row_with_links(tmp_path, web):
    # a pin: the web UI row has config + logs links and a known version
    svc = _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]], git={"meshcore-webui": "94dcc3d-test"})
    assert _mc_rows(svc)["r4"]["meshcore-webui"].get("version") == "94dcc3d-test"
    rows = _rows_of(_home(web, svc), "meshcore-webui")
    assert rows and all(r.find("a", class_="logslink") and _cver(r) == [] for r in rows)


def test_home_never_adds_the_version_to_a_row_with_only_links(tmp_path, web):
    # a pin: the running node (required: no Run, no Stop) has config + logs links, no action, and a known version
    svc = _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]], git={"meshcore-node": "v1.0.10-test"})
    assert _mc_rows(svc)["r4"]["meshcore-node"].get("version") == "v1.0.10-test"
    rows = _rows_of(_home(web, svc), "meshcore-node")
    assert rows and all(r.find("a", class_="logslink") and not r.find("div", class_="cact") and _cver(r) == []
                        for r in rows)


def test_home_never_adds_the_version_to_a_row_with_only_its_command_or_its_stop(tmp_path, web):
    # a pin, both sides of an interactive part with a known version: stopped, its row holds only the command to copy
    # (the caller's `extra` part); running, only its Stop (the `act` part)
    svc = _band(tmp_path, "reticulum", ["rns"], git={"nomadnet": "1.5.1-test"})
    assert _band_versions(svc, "reticulum")["nomadnet"] == "1.5.1-test"
    rows = _rows_of(_home(web, svc), "nomadnet")
    assert rows and all(r.find("div", class_="cmdbox") and _cver(r) == [] for r in rows)
    svc = _band(tmp_path, "reticulum", ["rns", "nomadnet"], git={"nomadnet": "1.5.1-test"})
    assert _band_versions(svc, "reticulum")["nomadnet"] == "1.5.1-test"
    rows = _rows_of(_home(web, svc), "nomadnet")
    assert rows and all(r.find("div", class_="cact") and not r.find("div", class_="cmdbox") and _cver(r) == []
                        for r in rows)


def test_home_shows_no_version_line_when_none_is_known(tmp_path, web):
    # a pin: the library without a checkout keeps its empty box
    rows = _rows_of(_home(web, _mc(tmp_path, {"r4": ["meshcore-node"]}, ports=[MC_NODE["r4"]])), MC_LIB)
    assert rows and all(_cver(r) == [] for r in rows)
