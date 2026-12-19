"""DEC-W39 (the decision on W247, "a function to delete a hardware row"): `lhpc hardware remove
<rid>` removes one radio's row under the hardware list's lock (W217). Without the confirm phrase `remove-<rid>` it is
a dry run that changes nothing. It is refused while the radio's daemon or a stack on it runs, naming them, from ONE
answer (radio_start.radio_activity). All the radio's data goes with the row. The id stays reserved (`retired` in
config/radios.toml): no later add takes it, no row may use it, and every later save keeps it. The boot planner still
refuses an item of a removed radio ("radio rN no longer exists") with its evidence named."""
from __future__ import annotations

import dataclasses
import socket
import subprocess
import sys
import tomllib

import pytest
import radios_fixture

from lhpc.core import boot_restore, commands, instances, radio_daemon, radio_start, radios, source_fs
from lhpc.core.config import update_stack_config
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "low", "loraham", "433"), radios.Radio("r2", "high", "loraham", "868"),
        radios.Radio("r3", "spare", "meshstick-1262", "868", enabled=False, usb_port="1-1.9"))


def _svc(tmp_path, monkeypatch, procs=(), running=()):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state").mkdir(exist_ok=True)
    radios_fixture.write(tmp_path, ROWS)
    monkeypatch.setattr(radio_start, "_daemon_procs", lambda svc: list(procs))
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, sid: sid in running)
    monkeypatch.setattr(ControllerService, "launch_band", lambda self, sid, default="": "868")
    return ControllerService(system=FakeSystem(files={"/proc/uptime": "100.0 200.0\n"}).system,
                             paths=Paths(runtime_root=tmp_path))


def _file(tmp_path) -> bytes:
    return (tmp_path / "config" / "radios.toml").read_bytes()


def _all(res) -> str:
    return " ".join([res.summary, *res.details, *res.next_commands])


def test_without_the_phrase_it_is_a_dry_run_that_changes_nothing(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    before = _file(tmp_path)
    for phrase in ("", "remove-r2", "remove r3", "REMOVE-R3"):
        res = radio_start.remove_radio(svc, "r3", phrase)
        assert not res.ok and res.data.get("reason") == "dry-run", res.summary
        assert "lhpc hardware remove r3 --confirm-phrase remove-r3" in res.next_commands
        assert _file(tmp_path) == before


def test_the_phrase_removes_the_row_and_reserves_the_id(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok, res.summary
    state = radios.load(svc._paths)
    assert [r.id for r in state.radios] == ["r1", "r2"] and state.retired == ("r3",)
    assert radios.next_id(state.radios, state.retired) == "r4"


def test_a_save_after_a_remove_keeps_the_reserved_id(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    state = radios.load(svc._paths)
    assert radios.save(svc._paths, (*state.radios, radios.Radio("r4", "more", "meshstick-1262", "868", enabled=False,
                                                                      usb_port="1-1.5"))) == []
    assert radios.load(svc._paths).retired == ("r3",)


def test_a_row_with_a_reserved_id_is_refused(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    state = radios.load(svc._paths)
    before = _file(tmp_path)
    reasons = radios.save(svc._paths, (*state.radios, radios.Radio("r3", "again", "meshstick-1262", "868", enabled=False,
                                                                       usb_port="1-1.5")))
    assert any("r3" in r and "reserved" in r for r in reasons), reasons
    assert _file(tmp_path) == before
    text = (before.decode() + '\n[[radio]]\nid = "r3"\nname = "again"\nmodel = "meshstick-1262"\nband = "868"\n'
            'enabled = false\nusb_port = "1-1.5"\n')
    assert radios.load_text(text).kind == radios.INVALID


def test_a_bad_retired_value_makes_the_list_invalid():
    for bad in ('retired = "r3"', 'retired = ["r0"]', 'retired = ["r3", "r3"]', "retired = [3]"):
        assert radios.load_text(bad + "\n").kind == radios.INVALID, bad
    assert radios.load_text('retired = ["r3"]\n').retired == ("r3",)


def test_it_is_refused_while_the_radios_daemon_runs(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, procs=[radio_daemon.DaemonProc(4242, "id", rid="r2", band="868")])
    before = _file(tmp_path)
    res = radio_start.remove_radio(svc, "r2", "remove-r2")
    assert not res.ok and res.data.get("reason") == "running"
    assert "its daemon" in res.summary and _file(tmp_path) == before


def test_it_is_refused_while_a_stack_on_it_runs_naming_it(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, running={"meshcore"})
    before = _file(tmp_path)
    res = radio_start.remove_radio(svc, "r2", "remove-r2")
    assert not res.ok and res.data.get("reason") == "running" and "meshcore" in res.summary
    assert _file(tmp_path) == before


def test_an_unknown_process_blocks_it_as_the_daemon(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, procs=[radio_daemon.DaemonProc(77, "unknown", reason="cannot tell")])
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and res.data.get("reason") == "running"


def test_the_refusal_and_the_dry_run_name_the_same_activity(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, running={"meshcore"})
    row = next(r for r in radios.load(svc._paths).radios if r.id == "r2")
    act = radio_start.radio_activity(svc, row)
    assert act and all(a in radio_start.remove_radio(svc, "r2", "").summary for a in act)


def test_no_such_radio_and_a_removed_one_are_refused(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    assert not radio_start.remove_radio(svc, "r9", "remove-r9").ok
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "already removed" in res.summary


# Every kind of file and folder a radio has; {r} is its id. A name that only starts or ends like it is another radio's.
KINDS = ("config/files/{r}/meshtasticd.yaml", "config/secrets/{r}/key", "logs/{r}/rf.log", "state/{r}/gps/feed",
         "state/kiss/{r}/id", "config/stacks/kiss@{r}.toml", "state/restart-required/daemon@{r}.json",
         "state/stop-intent/kiss@{r}.json", "state/interactive/chat@{r}.show", "logs/start-kiss-868-{r}.log",
         "logs/start-daemon-{r}.prev.log", "logs/web-start-kiss-{r}.log",
         "state/jobresults/web-start-kiss-{r}.log.json", "state/daemon-feed-floor-868-{r}")


def _fill(tmp_path, *rids) -> dict:
    """Every kind of file for each of `rids` -> {relative path: content}, by rid."""
    made = {r: {k.format(r=r): f"{k} of {r}" for k in KINDS} for r in rids}
    for files in made.values():
        for rel, text in files.items():
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_text(text)
    return made


def _left(tmp_path, files: dict) -> dict:
    return {rel: (tmp_path / rel).read_text() for rel in files if (tmp_path / rel).exists()}


@pytest.mark.parametrize("gone,stay", [("r3", ("r1", "r2", "r13", "r33")), ("r1", ("r2", "r3", "r10", "r11", "r19"))])
def test_every_file_of_the_radio_goes_and_the_others_stay(tmp_path, monkeypatch, gone, stay):
    svc = _svc(tmp_path, monkeypatch)
    files = _fill(tmp_path, gone, *stay)
    with socket.socket(socket.AF_UNIX) as s:                  # a killed GPS bridge leaves its socket
        monkeypatch.chdir(tmp_path / "state" / gone / "gps")
        s.bind("gps.sock")
    copy = tmp_path / "config" / "files" / f"{gone}.bak"       # a copy the operator made
    copy.mkdir()
    (tmp_path / "state" / "locks").mkdir()
    (tmp_path / "state" / "locks" / f"daemon-{gone}.lock").write_text("")
    dry = radio_start.remove_radio(svc, gone, "")
    assert _left(tmp_path, files[gone]) == files[gone]        # the dry run deletes nothing
    res = radio_start.remove_radio(svc, gone, f"remove-{gone}")
    assert res.ok, res.summary
    assert _left(tmp_path, files[gone]) == {} and not (tmp_path / "state" / gone).exists()
    for r in stay:
        assert _left(tmp_path, files[r]) == files[r], r
    assert (tmp_path / "state" / "locks" / f"daemon-{gone}.lock").exists() and copy.is_dir()
    named = {d.removeprefix("  [goes] ") for d in dry.details if d.startswith("  [goes] ")}
    tops = {"/".join(rel.split("/")[:rel.split("/").index(gone) + 1]) if gone in rel.split("/") else rel
            for rel in files[gone]}
    assert {n for n in named if "/" in n and " " not in n} == tops


def _launched(svc, rid: str) -> None:
    """A launch record of kiss on `rid` whose process has ended."""
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, start_new_session=True) as p:
        stack = svc.stack("kiss")
        assert svc._lifecycle().record_launch(stack, stack.component(stack.main), p.pid, band="868", extra={"rid": rid})
        p.kill()


def test_its_page_ticks_launch_records_and_node_members_go_and_the_others_stay(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    local = tmp_path / "config" / "local.toml"
    local.write_text('[stackweb]\n"meshcore@r3_port" = 9000\n"meshcore@r3_access_mode" = "open"\n"meshcore@r1_port" = 9001\n'
                     '[firewall]\nallow_endpoints = "kiss-r3.tcp-8001,kiss-r1.tcp-8001"\n[operator]\ncallsign = "N0CALL"\n')
    for rid, owner in (("r1", "r3"), ("r2", "r1")):
        update_stack_config(svc._paths, "reticulum", {instances.MEMBER_OF: owner}, inst=commands.Instance(rid))
    for rid in ("r3", "r1"):
        _launched(svc, rid)
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"reason": "changes-pending"})
    dry = _all(radio_start.remove_radio(svc, "r3", ""))
    assert "kiss will not be restored at the next boot" in dry and "r1 no longer joins the Reticulum node of r3" in dry
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok, res.summary
    data = tomllib.loads(local.read_text())
    assert data["stackweb"] == {"meshcore@r1_port": 9001} and data["operator"] == {"callsign": "N0CALL"}
    assert data["firewall"]["allow_endpoints"] == "kiss-r1.tcp-8001"
    assert [r["rid"] for r in svc._lifecycle().owned_inventory()[0]] == ["r1"]
    assert [instances.member_of(svc, "reticulum", r) for r in ("r1", "r2")] == ["", "r1"]
    assert "A web page of r3 was on." in res.summary and "lhpc firewall --script" in res.summary
    assert res.next_commands == ["lhpc webserver apply", "lhpc firewall --script"]


@pytest.mark.parametrize("local,reason", [
    ('[stackweb]\n"meshcore@r3_port" = 0\n', "changes-pending"),                # the page was off, no tick
    ('[firewall]\nallow_endpoints = "kiss-r3.tcp-8001"\n', "not-installed"),     # no firewall of LHPC's to apply
])
def test_the_result_asks_for_an_apply_only_when_there_is_something_to_apply(tmp_path, monkeypatch, local, reason):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text(local)
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"reason": reason})
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok and res.summary == "r3 and all its data removed." and not res.next_commands


def test_a_delete_that_fails_is_named_and_the_rest_still_goes(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    files = _fill(tmp_path, "r3")["r3"]
    real = source_fs.rmtree_at

    def fails(paths, path, **kw):
        if path.name == "r3" and path.parent.name == "logs":
            raise PermissionError("no")
        real(paths, path, **kw)
    monkeypatch.setattr(source_fs, "rmtree_at", fails)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "logs/r3 (no)" in res.summary
    assert [r.id for r in radios.load(svc._paths).radios] == ["r1", "r2"]
    assert list(_left(tmp_path, files)) == ["logs/r3/rf.log"]


def test_a_launch_record_that_stays_is_named(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    _launched(svc, "r3")
    monkeypatch.setattr(Lifecycle, "_remove_record", lambda self, rec: False)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "state/owned/" in res.summary


def test_a_list_that_cannot_be_saved_keeps_the_radio_and_its_data(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    files = _fill(tmp_path, "r3")["r3"]
    monkeypatch.setattr(radios, "save", lambda *a, **kw: ("the disk is full",))
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "the disk is full" in res.summary and _left(tmp_path, files) == files


def test_a_link_goes_and_its_target_stays(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("x")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "r3").symlink_to(target)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    assert not (tmp_path / "logs" / "r3").is_symlink() and (target / "keep").read_text() == "x"


def _link(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to("/nowhere")


def _a_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def _broken_toml(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[stackweb\n")


UNREADABLE = [("config/local.toml", _broken_toml), ("config/stacks/reticulum@r1.toml", _broken_toml),
              ("config/files", _link), ("state/owned", _a_file)]


@pytest.mark.parametrize("rel,spoil", UNREADABLE, ids=[rel for rel, _ in UNREADABLE])
def test_data_that_cannot_be_read_stops_the_remove(tmp_path, monkeypatch, rel, spoil):
    svc = _svc(tmp_path, monkeypatch)
    spoil(tmp_path / rel)
    before = _file(tmp_path)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "cannot be read" in res.summary and rel in res.summary and _file(tmp_path) == before


def test_the_same_list_written_again_is_another_revision(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    old, before = radios.revision(svc._paths), _file(tmp_path)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    radios_fixture.write(tmp_path, ROWS)
    (tmp_path / "logs" / "r3").mkdir(parents=True)
    res = radio_start.remove_radio(svc, "r3", "remove-r3", old)
    assert _file(tmp_path) == before and not res.ok and "changed after this page was opened" in res.summary
    assert (tmp_path / "logs" / "r3").is_dir()


def test_a_list_that_changes_while_the_page_is_made_makes_the_page_old(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    real = radio_start.radio_data.find_all

    def changed_meanwhile(paths, rows):
        radios_fixture.write(tmp_path, (*ROWS[:2], dataclasses.replace(ROWS[2], name="renamed")))
        return real(paths, rows)
    with monkeypatch.context() as m:
        m.setattr(radio_start.radio_data, "find_all", changed_meanwhile)
        page = radio_start.remove_plan(svc, "r3")
    res = radio_start.remove_radio(svc, "r3", "remove-r3", page["revision"])
    assert not res.ok and "changed after this page was opened" in res.summary
    assert [r.name for r in radios.load(svc._paths).radios] == ["low", "high", "renamed"]


def test_a_start_that_began_before_the_remove_is_refused(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    r3 = commands.Instance("r3", band="868")

    def refusal():
        res = svc._start_outer_refusal("kiss", [], "868", "", None, "", r3)[0]
        return res.summary if res else ""
    assert refusal() == ""
    moved = dataclasses.replace(ROWS[2], model="loraham", band="433", usb_port="")
    radios_fixture.write(tmp_path, (ROWS[1], moved))
    assert "r3 runs on 433 MHz now" in refusal()
    radios_fixture.write(tmp_path, ROWS)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    assert "kiss@r3: r3 is not in the hardware list" in refusal()


def test_a_save_for_a_removed_radio_writes_nothing(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    r3 = commands.Instance("r3", band="868")
    assert svc.save_config_bundle("kiss", values={"kiss_port": "8111"}, inst=r3).ok
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    res = svc.save_config_bundle("kiss", values={"kiss_port": "8112"}, inst=r3)
    assert not res.ok and "r3 is not in the hardware list" in _all(res)
    assert not list((tmp_path / "config" / "stacks").glob("*@r3*"))


def test_after_a_remove_the_boot_planner_skips_its_item_naming_the_evidence(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    item = boot_restore.new_item("i1", "stack", target="kiss", band="868", evidence_ids=["L1"], rid="r3")
    plan = boot_restore.Plan(items=[item])
    boot_restore.radio_filter(plan, radios.load(svc._paths))
    assert plan.items == []
    assert plan.skipped == [{"stack": "kiss", "evidence_ids": ["L1"], "reason": "radio r3 no longer exists"}]


def test_the_cli_dry_run_and_the_remove(tmp_path, monkeypatch, capsys):
    from lhpc.adapters.cli.main import main
    _svc(tmp_path, monkeypatch)
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    before = _file(tmp_path)
    assert main(["hardware", "remove", "r3"]) != 0
    assert _file(tmp_path) == before and "remove-r3" in capsys.readouterr().out
    assert main(["hardware", "remove", "r3", "--confirm-phrase", "remove-r3"]) == 0, capsys.readouterr().out
    assert radios.load(Paths(runtime_root=tmp_path)).retired == ("r3",)


# ---- G1-C4: a save never writes over reserved ids it could not read -------------------------------------------------

@pytest.mark.parametrize("text", ['retired = "r3"\n', "[[radio\n", 'retired = ["r3", "r3"]\n'],
                         ids=["bad-retired", "not-toml", "twice"])
def test_a_save_over_a_file_whose_reserved_ids_cannot_be_read_writes_nothing(tmp_path, monkeypatch, text):
    svc = _svc(tmp_path, monkeypatch)
    p = tmp_path / "config" / "radios.toml"
    p.write_text(text)
    reasons = radios.save(svc._paths, ROWS)
    assert reasons == ["radios.toml cannot be read, so its reserved ids (retired) are unknown; nothing written"]
    assert p.read_text() == text


def test_a_save_with_no_file_has_no_reserved_ids(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "radios.toml").unlink()
    assert radios.save(svc._paths, ROWS) == [] and radios.load(svc._paths).retired == ()
