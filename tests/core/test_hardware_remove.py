"""DEC-W39 (the decision on W247, "a function to delete a hardware row"): `lhpc hardware remove
<rid>` removes one radio's row under the hardware list's lock (W217). Without the confirm phrase `remove-<rid>` it is
a dry run that changes nothing. It is refused while the radio's daemon or a stack on it runs, naming them, from ONE
answer (radio_start.radio_activity). All the radio's data goes with the row, and a later add may take the id again; an
id with old data is skipped until the same remove deletes the data. The boot planner still refuses an item of a removed
radio ("radio rN no longer exists") with its evidence named."""
from __future__ import annotations

import dataclasses
import socket
import subprocess
import sys
import tomllib

import pytest
import radios_fixture
import repo_paths

from lhpc.core import boot_restore, commands, config, instances, radio_daemon, radio_data, radio_start, radios, source_fs, usb_access
from lhpc.core.config import update_stack_config
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.radio_detect import run
from lhpc.core.services import ControllerService

ROWS = (radios.Radio("r1", "low", "loraham", "433"), radios.Radio("r2", "high", "loraham", "868"),
        radios.Radio("r3", "spare", "meshstick-1262", "868", enabled=False, usb_port="1-1.9"))

SETUP = "loraham"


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


def test_the_phrase_removes_the_row_and_frees_the_id(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    _fill(tmp_path, "r3")
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok, res.summary
    state = radios.load(svc._paths)
    assert [r.id for r in state.radios] == ["r1", "r2"]
    assert radios.next_id(state.radios, svc._paths) == "r3"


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
    assert not res.ok and "there is no radio r3" in res.summary


# Every kind of file and folder a radio has; {r} is its id. A name that only starts or ends like it is another radio's.
KINDS = ("config/files/{r}/meshtasticd.yaml", "config/secrets/{r}/key", "logs/{r}/rf.log", "state/{r}/gps/feed",
         "config/stacks/kiss@{r}.toml", "config/stacks/old-kiss@{r}.toml", "state/restart-required/daemon@{r}.json",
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
    copies = [tmp_path / rel for rel in (                     # the operator's own, one per place LHPC looks in
        f"config/files/{gone}.bak/x", f"config/stacks/kiss@{gone}.toml.bak", f"state/restart-required/kiss@{gone}.json.old",
        f"state/stop-intent/kiss@{gone}.json.old", f"state/interactive/chat@{gone}.show.bak", f"state/old/{gone}/x",
        f"config/stacks/Copy of kiss@{gone}.toml", f"logs/start-kiss old-{gone}.log", f"state/interactive/kiss@{gone}.show/x",
        f"state/jobresults/web-start-kiss old-{gone}.log.json", f"state/daemon-feed-floor-868 old-{gone}")]
    for copy in copies:
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text("mine")
    link = tmp_path / "state" / "stop-intent" / f"chat@{gone}.json"          # goes as itself, the folder it names stays
    link.symlink_to(tmp_path / "state" / "old")
    (tmp_path / "state" / "locks").mkdir()
    (tmp_path / "state" / "locks" / f"daemon-{gone}.lock").write_text("")
    dry = radio_start.remove_radio(svc, gone, "")
    assert _left(tmp_path, files[gone]) == files[gone]        # the dry run deletes nothing
    res = radio_start.remove_radio(svc, gone, f"remove-{gone}")
    assert res.ok, res.summary
    assert _left(tmp_path, files[gone]) == {} and not (tmp_path / "state" / gone).exists() and not link.is_symlink()
    for r in stay:
        assert _left(tmp_path, files[r]) == files[r], r
    assert (tmp_path / "state" / "locks" / f"daemon-{gone}.lock").exists() and all(c.read_text() == "mine" for c in copies)
    named = {d.removeprefix("  [goes] ") for d in dry.details if d.startswith("  [goes] ")}
    tops = {"/".join(rel.split("/")[:rel.split("/").index(gone) + 1]) if gone in rel.split("/") else rel
            for rel in files[gone]}
    assert {n for n in named if "/" in n and " " not in n} == tops | {str(link.relative_to(tmp_path))}


def test_a_folder_that_takes_a_files_place_before_the_delete_stays_and_is_named(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    _fill(tmp_path, "r3")
    settings, real = tmp_path / "config" / "stacks" / "kiss@r3.toml", radio_data.delete

    def late(*args):
        settings.unlink()
        settings.mkdir()
        (settings / "keep").write_text("mine")
        return real(*args)
    monkeypatch.setattr(radio_data, "delete", late)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "config/stacks/kiss@r3.toml" in res.summary
    assert (settings / "keep").read_text() == "mine" and not (tmp_path / "state" / "r3").exists()


def _launched(svc, rid: str) -> None:
    """A launch record of kiss on `rid` whose process has ended."""
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, start_new_session=True) as p:
        stack = svc.stack("kiss")
        assert svc._lifecycle().record_launch(stack, stack.component(stack.main), p.pid, band="868", extra={"rid": rid})
        p.kill()


@pytest.mark.parametrize("ticks, left", [
    ('"kiss-r3.tcp-8001,kiss-r1.tcp-8001"', "kiss-r1.tcp-8001"),
    ('["kiss-r3.tcp-8001", "kiss-r1.tcp-8001"]', ["kiss-r1.tcp-8001"]),
    ('["kiss-r3.tcp-8001", "x,kiss-r1.tcp-8001"]', ["x,kiss-r1.tcp-8001"])],            # no tick of r1: it stays none
    ids=["text", "TOML list", "comma in an entry"])
def test_its_page_ticks_launch_records_and_node_members_go_and_the_others_stay(tmp_path, monkeypatch, ticks, left):
    svc = _svc(tmp_path, monkeypatch)
    local = tmp_path / "config" / "local.toml"
    local.write_text('[stackweb]\n"meshcore@r3_port" = 9000\n"meshcore@r3_access_mode" = "open"\n"meshcore@r1_port" = 9001\n'
                     f'[firewall]\nallow_endpoints = {ticks}\n[operator]\ncallsign = "N0CALL"\n')
    for rid, owner in (("r1", "r3"), ("r2", "r1")):
        update_stack_config(svc._paths, "reticulum", {instances.MEMBER_OF: owner}, inst=commands.Instance(rid))
    for rid in ("r3", "r1"):
        _launched(svc, rid)
    (tmp_path / "config" / "nginx").mkdir()
    (tmp_path / "config" / "nginx" / "lhpc.conf").write_text("    # meshcore@r3 web UI -> 127.0.0.1:8446\n")
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"reason": "changes-pending"})
    dry = _all(radio_start.remove_radio(svc, "r3", ""))
    assert "kiss will not be restored at the next boot" in dry and "r1 no longer joins the Reticulum node of r3" in dry
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok, res.summary
    data = tomllib.loads(local.read_text())
    assert data["stackweb"] == {"meshcore@r1_port": 9001} and data["operator"] == {"callsign": "N0CALL"}
    assert data["firewall"]["allow_endpoints"] == left
    assert [r["rid"] for r in svc._lifecycle().owned_inventory()[0]] == ["r1"]
    assert [instances.member_of(svc, "reticulum", r) for r in ("r1", "r2")] == ["", "r1"]
    assert "nginx may still have a web page of r3." in res.summary and "lhpc firewall --script" in res.summary
    assert res.next_commands == ["lhpc firewall --script", "lhpc webserver apply"]


RETICULUM = ('[stackweb]\n"reticulum@r3_port" = 8460\n"reticulum@r3_mode" = "lan"\n"reticulum@r3_allowed_cidrs" = '
             '"192.168.1.0/24"\n"meshcore@r3_port" = 9000\n')


def _pages_in(dry) -> tuple:
    """Of the dry run's lines about web pages: (Reticulum's stays, the radio's own go)."""
    return (any("[stays]" in line and "MeshChat" in line and "page" in line for line in dry.details),
            any("[goes]" in line and "web pages" in line for line in dry.details))


def _stackweb(tmp_path) -> dict:
    return tomllib.loads((tmp_path / "config" / "local.toml").read_text())["stackweb"]


def test_the_dry_run_names_no_page_that_goes_when_only_reticulums_is_saved(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text('[stackweb]\n"reticulum@r3_port" = 8460\n')
    dry = radio_start.remove_radio(svc, "r3", "")
    assert _pages_in(dry) == (True, False)


def test_reticulums_page_settings_move_to_the_lowest_radio_left(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text(RETICULUM)
    dry = radio_start.remove_radio(svc, "r3", "")
    assert _pages_in(dry) == (True, True)                                   # the MeshCore page's go
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    assert _stackweb(tmp_path) == {"reticulum@r1_port": 8460, "reticulum@r1_mode": "lan",
                                   "reticulum@r1_allowed_cidrs": "192.168.1.0/24"}
    assert [(p.swc.port, p.swc.mode) for p in svc._stack_web_proxies()] == [(8460, "lan")]
    assert radio_start.old_data(svc) == ((), "")


def test_the_settings_reticulums_page_uses_replace_the_other_entry(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text(
        '[stackweb]\n"reticulum@r1_port" = 8460\n"reticulum@r1_mode" = "local"\n"reticulum@r3_port" = 8461\n'
        '"reticulum@r3_mode" = "public"\n"reticulum@r3_allowed_cidrs" = "0.0.0.0/0"\n')
    dry = radio_start.remove_radio(svc, "r1", "")
    assert _pages_in(dry) == (True, False)
    assert radio_start.remove_radio(svc, "r1", "remove-r1").ok
    assert _stackweb(tmp_path) == {"reticulum@r3_port": 8460, "reticulum@r3_mode": "local"}


@pytest.mark.parametrize("other, left", [("", "r1"), ("r2", "r2")])
def test_reticulums_page_settings_stay_when_every_radio_is_disabled(tmp_path, monkeypatch, other, left):
    # `other`: a second saved entry. It is not the page's, so the removal must not bring it into use
    svc = _svc(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, tuple(dataclasses.replace(r, enabled=False) for r in ROWS))
    if other:
        config.save_stackweb_config(svc._paths, "reticulum@r2", port=8461, mode="public", allowed_cidrs=["0.0.0.0/0"])
        rid = "r1"
    else:
        rid = "r3"
    config.save_stackweb_config(svc._paths, f"reticulum@{rid}", port=8460, mode="lan", allowed_cidrs=["192.168.1.0/24"])
    assert _pages_in(radio_start.remove_radio(svc, rid, "")) == (True, False)
    assert radio_start.remove_radio(svc, rid, f"remove-{rid}").ok
    saved = _stackweb(tmp_path)
    assert {k: saved[k] for k in saved if k.endswith(("_port", "_mode"))} == {f"reticulum@{left}_port": 8460,
                                                                              f"reticulum@{left}_mode": "lan"}


def test_a_page_of_the_removed_radio_only_goes_with_it(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text('[stackweb]\n"meshtastic@r1_port" = 8448\n')
    assert svc.web_page("meshtastic@r1") is not None
    dry = radio_start.remove_radio(svc, "r1", "")
    assert _pages_in(dry) == (False, True)
    assert radio_start.remove_radio(svc, "r1", "remove-r1").ok
    assert _stackweb(tmp_path) == {}


@pytest.mark.parametrize("other, left", [("r2", {"reticulum@r2_port": 8461}), ("", {})])
def test_reticulums_page_settings_go_when_the_page_uses_another_entry_or_no_radio_is_left(tmp_path, monkeypatch, other,
                                                                                         left):
    svc = _svc(tmp_path, monkeypatch)
    if not other:
        radios_fixture.write(tmp_path, ROWS[2:])
    (tmp_path / "config" / "local.toml").write_text('[stackweb]\n"reticulum@r3_port" = 8460\n'
                                                    + (f'"reticulum@{other}_port" = 8461\n' if other else ""))
    dry = radio_start.remove_radio(svc, "r3", "")
    assert _pages_in(dry) == (False, True)
    assert radio_start.remove_radio(svc, "r3", "remove-r3").ok
    assert _stackweb(tmp_path) == left


@pytest.mark.parametrize("local,reason,lhpc_applies", [
    ('[stackweb]\n"meshcore@r3_port" = 9001\n', "changes-pending", False),      # nginx has no page of it, no tick
    ('[firewall]\nallow_endpoints = "kiss-r3.tcp-8001"\n', "not-installed", False),  # no firewall of LHPC's to apply
    ('[firewall]\nallow_endpoints = "kiss-r3.tcp-8001"\n', "changes-pending", True),  # its next pass does it
])
def test_the_result_asks_for_an_apply_only_when_there_is_something_to_apply(tmp_path, monkeypatch, local, reason,
                                                                            lhpc_applies):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "local.toml").write_text(local)
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"reason": reason})
    monkeypatch.setattr(ControllerService, "firewall_auto_ready", lambda self: lhpc_applies)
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


def test_an_nginx_config_that_cannot_be_read_asks_for_the_apply_that_repairs_it(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "nginx" / "lhpc.conf").mkdir(parents=True)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok and res.next_commands == ["lhpc webserver apply"]


def test_the_other_members_are_freed_when_one_cannot_be(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    for rid in ("r1", "r2"):
        update_stack_config(svc._paths, "reticulum", {instances.MEMBER_OF: "r3"}, inst=commands.Instance(rid))
    with open(tmp_path / "config" / "stacks" / "reticulum@r1.toml", "a") as fh:
        fh.write("\n[own]\nx = 1\n")                            # a table of the operator's own: LHPC does not write it back
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert not res.ok and "the Reticulum settings of r1 (" in res.summary and "r2" not in res.summary
    assert [instances.member_of(svc, "reticulum", r) for r in ("r1", "r2")] == ["r3", ""]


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
    assert [r.id for r in radios.load(Paths(runtime_root=tmp_path)).radios] == ["r1", "r2"]


# ---- an id is free when nothing is left of it; the old data of a removed radio --------------------------------------

def _file_of_r3(svc, root):
    (root / "config" / "files" / "r3").mkdir(parents=True)


def _page_of_r3(svc, root):
    (root / "config" / "local.toml").write_text('[stackweb]\n"meshcore@r3_port" = 9000\n')


def _tick_of_r3(svc, root):
    (root / "config" / "local.toml").write_text('[firewall]\nallow_endpoints = "kiss-r3.tcp-8001"\n')


def _record_of_r3(svc, root):
    _launched(svc, "r3")


def _member_of_r3(svc, root):
    update_stack_config(svc._paths, "reticulum", {instances.MEMBER_OF: "r3"}, inst=commands.Instance("r1"))


@pytest.mark.parametrize("leave", [_file_of_r3, _page_of_r3, _tick_of_r3, _record_of_r3, _member_of_r3])
def test_an_id_with_old_data_is_skipped_until_the_data_is_removed(tmp_path, monkeypatch, leave):
    svc = _svc(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, ROWS[:2])
    assert radios.next_id(ROWS[:2], svc._paths) == "r3" and radio_start.old_data(svc) == ((), "")
    leave(svc, tmp_path)
    assert radios.next_id(ROWS[:2], svc._paths) == "r4" and radio_start.old_data(svc) == (("r3",), "")
    before = radios.revision(svc._paths)
    dry = radio_start.remove_radio(svc, "r3", "")
    assert "r3 is no longer in the hardware list" in _all(dry) and "disable" not in _all(dry)
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok and "All old data of r3 removed." in res.summary, res.summary
    assert radios.next_id(ROWS[:2], svc._paths) == "r3" and radios.revision(svc._paths) == before
    assert radio_start.remove_radio(svc, "r3", "remove-r3").summary == "Not removed: there is no radio r3"


def test_the_reserved_ids_of_an_older_list_are_ignored_and_go_with_the_next_save(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, (dataclasses.replace(ROWS[0], id="r4"),))
    text = _file(tmp_path).decode()
    (tmp_path / "config" / "radios.toml").write_text('retired = ["r1", "r2", "r3"]\n' + text)
    (tmp_path / "logs" / "r1").mkdir(parents=True)
    state = radios.load(svc._paths)
    assert state.kind == radios.VALID and radios.next_id(state.radios, svc._paths) == "r2"
    assert radio_start.old_data(svc) == (("r1",), "")
    assert radio_start.set_enabled(svc, "r4", False)[0] and "retired" not in _file(tmp_path).decode()


@pytest.mark.parametrize("rel,spoil", [*UNREADABLE, ("config/nginx/lhpc.conf", _link)],
                         ids=[*(rel for rel, _ in UNREADABLE), "config/nginx/lhpc.conf"])
def test_no_radio_is_added_while_a_place_of_old_data_cannot_be_read(tmp_path, monkeypatch, rel, spoil):
    svc = _svc(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, ROWS[:1])
    spoil(tmp_path / rel)
    before = _file(tmp_path)
    ok, msg = radio_start.add_hat(svc, "waveshare-sx1262", "868")
    assert not ok and msg.startswith("Not added: ") and rel in msg and _file(tmp_path) == before
    sticks = usb_access.scan(repo_paths.REPO / "tests" / "data" / "usb_sysfs" / "meshstick")          # one, on 1-1.3
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: sticks)
    monkeypatch.setattr(run, "detect_stick", lambda svc, model, port: run.Detected("found", "found", "", ""))
    ok, msg, _box = radio_start.add_usb(svc, "meshstick-1262", "1-1.3")
    assert not ok and msg.startswith("Not added: ") and rel in msg and _file(tmp_path) == before
    if "@r1" not in rel:                                       # without a list no radio's settings are read
        (tmp_path / "config" / "radios.toml").unlink()
        ok, msg = radio_start.setup_radios(svc._paths, SETUP)
        assert not ok and msg.startswith("hardware list: not written: ") and rel in msg
        assert not (tmp_path / "config" / "radios.toml").exists()


def test_the_first_list_of_a_box_skips_an_id_with_old_data(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    (tmp_path / "config" / "radios.toml").unlink()
    (tmp_path / "logs" / "r1").mkdir(parents=True)
    assert radio_start.setup_radios(svc._paths, SETUP)[0]
    assert [r.id for r in radios.load(svc._paths).radios] == ["r2", "r3"]


@pytest.mark.parametrize("procs,why", [
    ([radio_daemon.DaemonProc(4242, "id", rid="r1", band="868")], "its daemon"),
    ([radio_daemon.DaemonProc(4242, "no-id", band="433")], "its daemon"),
    ([radio_daemon.DaemonProc(4242, "unknown", reason="cannot tell")], "its daemon"),
    ([radio_daemon.DaemonProc(4242, "id", rid="r4", band="868")], ""),            # a radio of the list
], ids=["its-id", "no-id", "not-read", "r4"])
def test_old_data_stays_while_a_daemon_may_run_on_the_id(tmp_path, monkeypatch, procs, why):
    svc = _svc(tmp_path, monkeypatch, procs=procs)
    radios_fixture.write(tmp_path, (dataclasses.replace(ROWS[1], id="r4"),))
    files = _fill(tmp_path, "r1")["r1"]
    res = radio_start.remove_radio(svc, "r1", "remove-r1")
    assert res.ok is not bool(why) and why in res.summary
    assert _left(tmp_path, files) == (files if why else {})


@pytest.mark.parametrize("rid,refused", [("", True), ("r1", True), ("r4", False)], ids=["no-radio", "r1", "r4"])
def test_old_data_stays_while_a_stack_may_run_on_the_id(tmp_path, monkeypatch, rid, refused):
    _svc(tmp_path, monkeypatch)
    argv = radios_fixture.kiss_on(rid, tmp_path) if rid else ["/x/loraham-kiss-tnc"]
    svc = ControllerService(system=FakeSystem(cmdlines_data={4242: argv}).system, paths=Paths(runtime_root=tmp_path))
    radios_fixture.write(tmp_path, (dataclasses.replace(ROWS[1], id="r4"),))
    files = _fill(tmp_path, "r1")["r1"]
    res = radio_start.remove_radio(svc, "r1", "remove-r1")
    assert res.ok is not refused and ("stop kiss" in res.summary) is refused, res.summary
    assert _left(tmp_path, files) == (files if refused else {})


def test_an_old_ids_firewall_tick_asks_for_no_script(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    radios_fixture.write(tmp_path, ROWS[:2])
    _tick_of_r3(svc, tmp_path)
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"reason": "changes-pending"})
    res = radio_start.remove_radio(svc, "r3", "remove-r3")
    assert res.ok and res.summary == "All old data of r3 removed." and not res.next_commands
