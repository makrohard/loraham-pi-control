"""The Reticulum node's config is node-wide (plan reti v21 §1d, B3 design note v2): one `[[LoRa <rid>]]` section per
interface — the owner's, enabled, and each intended member's (its saved `member_of`), rendered disabled from its OWN
settings — and one section of every other kind; a 433 radio is never one (Reticulum runs on 868 only). A radio that
is a member never starts as an owner. Box H:
r1 loraham 433, r2 loraham 868 (SPI), r3 CH341-RFM98 433 and r4 PineDio 868 (USB)."""
from __future__ import annotations

import dataclasses
import os
import re

import pytest
import radios_fixture
from interrupts import FAILURES, durable_writes, run_interrupted

from lhpc.adapters.cli import main as cli
from lhpc.core import instances, radios, service_config_files
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ActionResult, ControllerService

BOX_H = radios_fixture.BOX_H


def _save(tmp_path, rid, **keys):
    d = tmp_path / "config" / "stacks"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"reticulum@{rid}.toml").write_text("".join(f'{k} = "{v}"\n' for k, v in keys.items()))


def _svc(tmp_path, rows=BOX_H):
    radios_fixture.write(tmp_path, rows)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _render(tmp_path, svc, rid="r2"):
    writes = svc.write_config_files("rns", "868", inst=instances.copy_of(svc, "reticulum", rid)[0])
    assert all(w.status == "written" for w in writes if w.component == "rns"), writes
    return (tmp_path / "state" / "reticulum" / "config").read_text()


def _sections(text):
    return re.findall(r"^\s*\[\[([^\[\]]+)\]\]\s*$", text, re.M)


def _keys(text, rid):
    """{key: value} of interface `rid`'s block (read here, not with the code under test)."""
    block = re.search(rf"^\s*\[\[LoRa {rid}\]\]\s*$(.*?)(?=^\s*\[)", text, re.M | re.S).group(1)
    return dict(ln.strip().split(" = ", 1) for ln in block.splitlines() if " = " in ln and ln.strip()[:1] != "#")


def test_an_owner_alone_renders_its_own_named_interface_and_the_runner_names_it(tmp_path):
    svc = _svc(tmp_path)
    text = _render(tmp_path, svc)
    # red-before (466de981): one bare [[LoRa]] section and `--interface LoRa`
    assert _sections(text) == ["LoRa r2", "Client access", "Internet"]
    argv = svc.manual_start_command(svc.stack("reticulum").component("rns"), instances.copy_of(svc, "reticulum", "r2")[0])
    assert "--interface 'LoRa r2'" in argv


def test_members_render_disabled_from_their_own_settings_and_band(tmp_path):
    svc = _svc(tmp_path, (*BOX_H[:2], dataclasses.replace(BOX_H[2], enabled=False), BOX_H[3]))
    _save(tmp_path, "r4", member_of="r2", dp_FREQ="868.300")             # r4 (868, USB, daemon): a member of r2; B2: its
    #                                                                      radio values are its own daemon panel's
    _save(tmp_path, "r1", member_of="r2")                                   # r1 (433): absent, Reticulum runs on 868 only
    _save(tmp_path, "r3", member_of="r2")                                   # r3: disabled radio -> absent
    text = _render(tmp_path, svc)
    # red-before (466de981): no member section at all
    assert _sections(text) == ["LoRa r2", "LoRa r4", "Client access", "Internet"]
    owner, r4 = _keys(text, "r2"), _keys(text, "r4")
    assert (owner["enabled"], r4["enabled"]) == ("yes", "no")
    assert (r4["band"], r4["frequency"]) == ("868", "868300000")
    assert owner["frequency"] == "868500000" and r4["type"] == "LoRaDaemonInterface"
    assert text.count("# Attach point for external clients") == 1            # the next section's comment stays its own


# what rns-lora-interface v0.4.0 (f196175) requires of a daemon section: docs/daemon-interface.md, section.py:100-142
DAEMON_REQUIRED = ("type", "band", "frequency", "conf_socket", "data_socket")


def test_every_daemon_interface_the_node_renders_has_the_keys_the_interface_requires(tmp_path):
    # RETI-SOCKET: the owner and each member, each with ITS OWN radio's sockets; rf_log_path whenever rf_log is on
    svc = _svc(tmp_path, (*BOX_H[:2], dataclasses.replace(BOX_H[2], enabled=False), BOX_H[3]))
    _save(tmp_path, "r4", member_of="r2")
    text = _render(tmp_path, svc)
    for rid in ("r2", "r4"):
        k = _keys(text, rid)
        assert k["type"] == "LoRaDaemonInterface", (rid, k)
        # red-before (666d3661): conf_socket missing in both blocks
        assert [key for key in DAEMON_REQUIRED if not k.get(key)] == [], (rid, k)
        assert (k["conf_socket"], k["data_socket"]) == (f"{tmp_path}/state/loraham/loraconf-{rid}.sock",
                                                        f"{tmp_path}/state/loraham/loraf-{rid}.sock"), rid
        assert k.get("rf_log") != "on" or k.get("rf_log_path") == f"{tmp_path}/logs/{rid}/rf-reticulum.log", (rid, k)


def test_a_member_of_another_node_or_an_spi_member_on_a_usb_radio_is_absent(tmp_path):
    usb868 = [radios.Radio(r, f"pine {r}", "pinedio-usb-1262", "868", usb_serial=f"PINE000{r[1]}") for r in ("r5", "r6")]
    svc = _svc(tmp_path, (*BOX_H, *usb868))                                 # 868 radios: Reticulum runs on 868 only
    _save(tmp_path, "r4", member_of="r2")                                   # the one eligible member
    _save(tmp_path, "r5", member_of="r4")                                   # another owner's member
    _save(tmp_path, "r6", member_of="r2", backend="spi")                    # spi on a USB radio: not eligible (C2)
    _save(tmp_path, "r2", member_of="r2")                                   # the owner itself (C1 b)
    # red-before (466de981): no member section at all
    assert _sections(_render(tmp_path, svc)) == ["LoRa r2", "LoRa r4", "Client access", "Internet"]


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    calls = []
    monkeypatch.setattr(ControllerService, "run_action", lambda self, op, target, **kw: (
        calls.append((op, target, getattr(kw.get("inst"), "rid", None))), ActionResult(True, "ok", data={"changes": 1}))[1])

    def run(*argv):
        radios_fixture.write(tmp_path, BOX_H)
        return cli.main(list(argv)), capsys.readouterr(), calls
    return run


def test_a_member_radio_never_starts_as_an_owner_and_a_loop_starts_neither(tmp_path, box):
    _save(tmp_path, "r4", member_of="r2")
    # red-before (466de981): rc 0, reticulum@r4 started as a node of its own
    rc, out, calls = box("stack", "start", "reticulum@r4", "--yes")
    assert (rc, calls) == (1, []) and "reticulum@r4 is a member of the node on r2: start reticulum@r2, or remove r4" in out.err
    _save(tmp_path, "r2", member_of="r4")                                   # a loop (hand edits only)
    for rid in ("r2", "r4"):
        rc, out, calls = box("stack", "start", f"reticulum@{rid}", "--yes")
        assert (rc, calls) == (1, []) and "is a member of the node on" in out.err


def test_one_interface_block_is_swapped_removed_or_added_and_nothing_else_moves(tmp_path):
    from lhpc.core import reticulum_node
    svc = _svc(tmp_path)
    _save(tmp_path, "r4", member_of="r2")
    text = _render(tmp_path, svc)
    r4 = reticulum_node.section_text(text, "r4")
    gone = reticulum_node.replace_section(text, "r4", "")
    assert _sections(gone) == ["LoRa r2", "Client access", "Internet"]
    assert r4 in text and gone == text.replace(r4, "", 1)
    back = reticulum_node.replace_section(gone, "r4", r4)                # added right after the last LoRa block
    assert back == text
    swapped = reticulum_node.replace_section(text, "r4", r4.replace("enabled = no", "enabled = yes"))
    assert [a for a, b in zip(text.splitlines(), swapped.splitlines(), strict=True) if a != b] == ["    enabled = no"]


LIMIT = ("ic_burst_freq", "ic_burst_freq_new", "ic_max_held_announces")     # Reticulum's keys, on the Internet interface


def _limits(text):
    """(the announce-limit lines of the `[[Internet]]` block, the same lines anywhere else in the config)."""
    head, body = re.split(r"^\s*\[\[Internet\]\]\s*$", text, maxsplit=1, flags=re.M)
    found = [[ln.strip() for ln in part.splitlines() if re.match(r"\s*ic_", ln)] for part in (body, head)]
    return sorted(found[0]), found[1]


def test_the_default_writes_the_config_of_a_release_without_the_announce_limit(tmp_path, monkeypatch):
    """`internet_announces = all`, the default: byte for byte the config that comes out without the three rows."""
    svc = _svc(tmp_path)
    default = _render(tmp_path, svc)
    assert svc.save_config("reticulum", {"file_internet_announces": "all"}).ok
    chosen = _render(tmp_path, svc)
    real, left_out = service_config_files.update_ini, []

    def without(base, params, values, subst):
        rows = [p for p in params if p.key not in LIMIT]
        left_out.append(len(params) - len(rows))
        return real(base, rows, values, subst)
    monkeypatch.setattr(service_config_files, "update_ini", without)
    assert _render(tmp_path, svc) == default == chosen and left_out == [3]


def test_announces_of_unknown_internet_stations_are_held_back_when_it_is_chosen(tmp_path):
    """`internet_announces = contacted` sets Reticulum's announce limit on the Internet interface to 0, and `all` takes it
    out again. The two hidden rows follow the choice: a save refuses them, and a value edited into the file by hand
    does not count."""
    svc = _svc(tmp_path)
    for choice, want in (("contacted", [f"{key} = 0" for key in LIMIT]), ("all", [])):
        assert svc.save_config("reticulum", {"file_internet_announces": choice}).ok
        assert _limits(_render(tmp_path, svc)) == (want, []), choice
        _save(tmp_path, "r2", file_internet_announces=choice, file_internet_announces_new="7", file_internet_announces_held="7")
        assert _limits(_render(tmp_path, svc)) == (want, []), f"{choice}: a hidden row edited by hand"
        (tmp_path / "config" / "stacks" / "reticulum@r2.toml").unlink()
    for row in ("internet_announces_new", "internet_announces_held"):
        r = svc.save_config("reticulum", {f"file_{row}": "7"})
        assert not r.ok and f"{row}: derived: LHPC computes it" in r.details, r.details


def _path_list(tmp_path):
    """Reticulum's saved path list, as a node that ran with transport on leaves it."""
    paths = tmp_path / "state" / "reticulum" / "storage" / "destination_table"
    paths.parent.mkdir(parents=True, exist_ok=True)
    paths.write_bytes(b"\x90")
    return paths


def test_reticulums_path_list_goes_once_when_the_limit_begins(tmp_path):
    """Every station in the saved path list counts as known, so the list of a run without the limit goes at the first
    start with it. Later starts keep it, and so does every start without the limit."""
    svc = _svc(tmp_path)
    config = tmp_path / "state" / "reticulum" / "config"

    def last(data):                                       # the config of the last start, which LHPC writes read-only
        config.unlink()
        config.write_bytes(data)

    def kept(choice, render_only=False):
        _save(tmp_path, "r2", file_internet_announces=choice)
        paths = _path_list(tmp_path)
        if render_only:
            svc.write_config_files("rns", "868", inst=instances.copy_of(svc, "reticulum", "r2")[0], _render_only=True)
        else:
            _render(tmp_path, svc)
        return paths.exists()

    assert kept("all")
    assert kept("contacted", render_only=True), "a check renders the config and changes nothing"
    assert not kept("contacted"), "the list of a run without the limit"
    assert kept("contacted"), "the list of a run with the limit"
    last(config.read_bytes().replace(b"ic_burst_freq_new = 0", b"ic_burst_freq_new = 3"))
    assert not kept("contacted"), "a run with a part of the limit"
    last(b"\xff\xfe")
    assert not kept("contacted"), "nobody can tell how the last run took stations in"
    config.unlink()
    assert not kept("contacted"), "no config of a last run"
    last(b"\xff\xfe")
    assert kept("all"), "without the limit the list is never touched"
    assert not kept("contacted"), "switched back and on again"


START_WRITES = [("unlink", "state/reticulum/storage/destination_table"), ("atomic_write", "state/reticulum/config")]


@pytest.mark.parametrize("failure", sorted(FAILURES))
@pytest.mark.parametrize("point", range(len(START_WRITES)), ids=["before the delete", "before the config"])
def test_a_start_interrupted_as_the_limit_begins_is_made_up_for_by_the_next(tmp_path, monkeypatch, point, failure):
    """The list goes first and the config after it, so a break between the two leaves the old config, and the next start
    deletes the list again, also one that is back. The delete is safe on disk before the config is written."""
    svc = _svc(tmp_path)
    old = _render(tmp_path, svc)
    _save(tmp_path, "r2", file_internet_announces="contacted")
    paths, config = _path_list(tmp_path), tmp_path / "state" / "reticulum" / "config"
    inst = instances.copy_of(svc, "reticulum", "r2")[0]

    def start():
        return [(w.status, w.detail) for w in svc.write_config_files("rns", "868", inst=inst) if w.component == "rns"]
    log, outcome = run_interrupted(tmp_path, start, fail_at=point, exc=FAILURES[failure])
    assert log == START_WRITES[:point + 1] and config.read_text() == old
    assert isinstance(outcome, KeyboardInterrupt) or [status for status, _detail in outcome] == ["failed"], outcome
    paths = _path_list(tmp_path)
    synced, real = [], os.fsync

    def fsync(fd):
        real(fd)
        synced.append((os.path.basename(os.readlink(f"/proc/self/fd/{fd}")), paths.exists(), config.read_text() == old))
    monkeypatch.setattr(os, "fsync", fsync)
    with durable_writes(tmp_path) as log:
        assert start() == [("written", "")]
    assert log == START_WRITES and not paths.exists() and config.read_text() != old
    assert synced[0] == ("storage", False, True), "the folder of the deleted list is synced while the old config is there"


def test_a_path_list_that_cannot_be_deleted_fails_the_config_and_keeps_the_old_one(tmp_path):
    """The start is then blocked, and the next one tries again."""
    svc = _svc(tmp_path)
    before = _render(tmp_path, svc)
    (tmp_path / "state" / "reticulum" / "storage" / "destination_table").mkdir(parents=True)     # a folder in its place
    _save(tmp_path, "r2", file_internet_announces="contacted")
    writes = svc.write_config_files("rns", "868", inst=instances.copy_of(svc, "reticulum", "r2")[0])
    bad = [w for w in writes if w.component == "rns"]
    assert [w.status for w in bad] == ["failed"] and "destination_table" in bad[0].detail, writes
    assert (tmp_path / "state" / "reticulum" / "config").read_text() == before


def test_each_interface_writes_its_own_radios_rf_log(tmp_path):
    svc = _svc(tmp_path)
    _save(tmp_path, "r4", member_of="r2")                                   # r4 (868, daemon): Reticulum runs on 868 only
    text = _render(tmp_path, svc)
    # red-before (f429a19c): every section named the node's one file logs/rf-reticulum.log
    assert _keys(text, "r2")["rf_log_path"] == f"{tmp_path}/logs/r2/rf-reticulum.log"
    assert _keys(text, "r4")["rf_log_path"] == f"{tmp_path}/logs/r4/rf-reticulum.log"
    assert (tmp_path / "logs" / "r2").is_dir() and (tmp_path / "logs" / "r4").is_dir()   # the interface opens, never makes it
