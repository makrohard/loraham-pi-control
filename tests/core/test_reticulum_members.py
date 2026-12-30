"""Radios joined to the running Reticulum node, restart-free (plan reti v21 §1c-§1d, B5 design note v2): a start of a
further radio offers Connect; Connect = its intent + the ordinary start, whose rns step attaches (the node's RPC,
verified in its interface list, a member record on the owner's process) and launches nothing; a member's Stop detaches
it and never signals; the owner's Stop ends the memberships; every owner start reconciles the intended members; a
member's saved settings are checked first and reloaded live. The node's RPC is a fake (`Node`); its processes are real sleeps."""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import re
import os
import subprocess
import threading
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
import radios_fixture
from seams import seed_framing_driver

from lhpc.adapters.cli import main as cli
from lhpc.core import commands, daemon_control, instances, kill, radios
from lhpc.core import config as cfgmod
from lhpc.core import reticulum_members as _rm
from lhpc.core.assets import asset_path
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.outcomes import Outcome
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

PINE = radios_fixture.BOX_H[3]                                    # r4, PineDio 868 (USB): the daemon backend
SPI868 = (radios.Radio("r1", "b", "uputronics", "868", ce="ce1"),   # two SPI radios on 868 (Reticulum runs on 868 only)
          radios.Radio("r2", "a", "uputronics", "868", ce="ce0"))


# The refusals of the pinned interface's `loraham-rns-check-section` (rns-lora-interface f196175, section.py main/check)
# a member test can meet: a block of another type, a missing required key, a half IFAC.
_REQUIRED = ("band", "conf_socket", "data_socket", "frequency")


def _real_refusal(block: str) -> str:
    keys = dict(ln.strip().split(" = ", 1) for ln in block.splitlines() if " = " in ln and ln.strip()[:1] != "#")
    if keys.get("type") != "LoRaDaemonInterface":
        return f"type: {keys.get('type')!r} is not LoRaDaemonInterface"
    if missing := [k for k in _REQUIRED if not keys.get(k)]:
        return f"{missing[0]}: is required"
    if bool(keys.get("networkname")) != bool(keys.get("passphrase")):
        return "passphrase: IFAC needs both networkname and passphrase, or neither"
    return ""


_SCRIPT = str(asset_path("scripts/rns-node-rpc.py"))
_NO_ANSWER = "no answer: ConnectionRefusedError: [Errno 111] Connection refused"
_VERB = {"attach_interface": "attach", "detach_interface": "detach", "reload_interface": "reload"}


class Node:
    """The running node's RPC (the packaged rns-node-rpc.py under the node's venv python) and the interface's section
    check, as the box answers them. `port` is the node's shared port: "up" (the node answers), "free" (nothing on it) or
    "held" (taken, refusing connections). The pinned rnstatus (RNS 1.6.2) is modelled too, only so that the held state's
    test is red against the code that asked it: with the port held it starts an instance of its own from the node's
    config (Reticulum.py :486-491, :931-940) — the config's enabled interfaces come up (`own`), its `-j` lists them, an
    `--attach` of a disabled member block succeeds, a `--detach` finds nothing (rnstatus.py :181-209)."""

    def __init__(self, base):
        self.base, self.attached, self.calls = base, {"LoRa r2"}, []
        self.refuse_attach, self.unlisted, self.refuse_reload, self.check_line = set(), set(), set(), ""
        self.j_down, self.j_down_after = False, set()   # the interface list unanswered (a hung or busy RPC); from the op
        self.j_miss, self.j_miss_after = 0, {}           # the interface list unanswered N times after the op named
        self.port, self.own = "up", []                   # own: interfaces a second, private instance brought up

    def run(self, argv, timeout, cwd=None, env=None):
        tool = os.path.basename(argv[0])
        if tool == "loraham-rns-check-section":
            block = open(argv[1]).read()
            self.calls.append(("check", block))
            line = self.check_line or _real_refusal(block)
            return CommandResult(1, line + "\n", "") if line else CommandResult(0, "", "")
        if tool == "python" and argv[1:3] == ["-I", _SCRIPT]:
            self.calls.append(tuple(argv[4:]))
            return self._rpc(*argv[4:]) if self.port == "up" else CommandResult(2, "", _NO_ANSWER)
        if tool == "rnstatus":
            return self._rnstatus(argv[2], argv[3:])
        return self.base.run(argv, timeout, cwd=cwd, env=env)

    def _rpc(self, call, name=""):
        if call == "interface_stats":
            if self.j_miss:
                self.j_miss -= 1
                return CommandResult(2, "", _NO_ANSWER)
            if self.j_down:
                return CommandResult(2, "", _NO_ANSWER)
            return CommandResult(0, json.dumps({"interfaces": [{"name": f"LoRaSPIInterface[{n}]", "status": True}
                                                               for n in sorted(self.attached)]}), "")
        self.j_down = self.j_down or call in self.j_down_after
        self.j_miss = self.j_miss_after.get(call, self.j_miss)
        if call == "attach_interface" and name not in self.refuse_attach:
            self.attached |= {name} - self.unlisted
            return CommandResult(0, f"Interface {name} was attached", "")
        if call == "detach_interface":
            self.attached.discard(name)
            return CommandResult(0, f"Interface {name} was detached", "")
        if call == "reload_interface" and name not in self.refuse_reload:
            return CommandResult(0, f"Interface {name} was reloaded", "")
        return CommandResult(1, f"Could not {_VERB[call]} interface {name}", "")

    def _rnstatus(self, config_dir, args):
        self.calls.append(("rnstatus", *args))
        if self.port == "up":
            call = {"-j": "interface_stats", "--attach": "attach_interface", "--detach": "detach_interface",
                    "--reload": "reload_interface"}[args[0]]
            res = self._rpc(call, *args[1:])
            return CommandResult(min(res.returncode, 1), res.stdout, res.stderr.replace(_NO_ANSWER, _NO_SHARED))
        if self.port == "free":
            return CommandResult(1, "", _NO_SHARED)
        enabled = _enabled_blocks(open(os.path.join(config_dir, "config")).read())
        self.own.append(enabled)
        if args == ["-j"]:
            return CommandResult(0, json.dumps({"interfaces": [{"name": f"LoRaSPIInterface[{n}]", "status": True}
                                                               for n in enabled]}), "")
        if args[0] == "--attach":
            return CommandResult(0, f"Interface {args[1]} was attached", "")
        return CommandResult(1, f"The interface {args[1]} does not exist", "")


_NO_SHARED = "No shared RNS instance available to get status from"


def _enabled_blocks(config: str) -> list[str]:
    """The `[[...]]` sections of a Reticulum config whose `enabled` is yes (the ones an instance brings up)."""
    names, current = [], None
    for ln in config.splitlines():
        if m := re.fullmatch(r"\s*\[\[(.+)\]\]\s*", ln):
            current = m.group(1)
        elif current and re.fullmatch(r"\s*enabled\s*=\s*(yes|true|on)\s*", ln, re.IGNORECASE):
            names.append(current)
    return names


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Two SPI radios on 868 (r1, r2) on the direct driver and the r4 stick: the node starts on r2 (the owner)."""
    spawned = []

    def spawn(argv, log, cwd=None, env=None):
        open(str(log), "a").close()
        spawned.append(subprocess.Popen(["sleep", "120"], start_new_session=True,   # wallclock: a live launch, ended after the test; never paces
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        spawned[-1].argv = list(argv)
        return spawned[-1].pid
    radios_fixture.write(tmp_path, (*SPI868, PINE))
    radios_fixture.reticulum_backend(tmp_path, ["r1", "r2"])
    with (tmp_path / "config" / "stacks" / "reticulum@r2.toml").open("a") as f:   # MeshChat (selected by default) is no
        f.write('autostart_meshchat = "off"\n')                                  # process here: the owner node alone
    seed_framing_driver(tmp_path)
    for name, value in (("hardware_configured", lambda self: True), ("radio_bands", lambda self: ["868"]),
                        ("is_built", lambda self, c: True), ("_build_complete", lambda self, c: True),
                        ("_source_present", lambda self, c: True)):
        monkeypatch.setattr(ControllerService, name, value)
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp: [])
    fake = FakeSystem(paths={str(tmp_path / "state" / "reticulum" / "ready")})
    node = Node(FakeSystem())
    monkeypatch.setattr(fake, "run", node.run)
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(ControllerService, "_lifecycle",
                        lambda self: Lifecycle(self._paths, self.stacks(), self.config(), self._system, spawn=spawn))
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
    box = type("Box", (), {"svc": svc, "node": node, "spawned": spawned, "root": tmp_path, "fake": fake})
    yield box
    for p in spawned:
        p.terminate()
        p.wait()


def _start(box, rid):
    return box.svc.start("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", rid)[0])


def _member(box, rid):
    return [r for r in box.svc._lifecycle().owned_records("rns", role=None, rid=rid) if r.get("member_of")]


def _intent(box, rid):
    return instances.member_of(box.svc, "reticulum", rid)


def _sections(box):
    return [ln.strip() for ln in (box.root / "state" / "reticulum" / "config").read_text().splitlines()
            if ln.strip()[:7] == "[[LoRa "]


def _owner_up(box):
    res = _start(box, "r2")
    assert res.ok, res.summary + "\n".join(res.details)
    return box.spawned[-1]


def test_a_start_of_another_radio_offers_connect_and_names_the_join(box):
    _owner_up(box)
    plan = box.svc.start("reticulum", inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    # red-before (064363de): "'reticulum' runs one instance at a time (one node, fixed ports): reticulum@r2 runs"
    assert not plan.ok and plan.summary == ("Reticulum runs on r2. Connect r1 to that node? (live, no restart) "
                                            "Restart MeshChat afterwards to see r1 in its interfaces.")
    assert plan.next_commands == ["lhpc stack start reticulum@r1 --join --yes"]


def test_join_attaches_verifies_records_and_launches_nothing(box, capsys):
    owner = _owner_up(box)
    launched = len(box.spawned)
    # red-before (064363de): `--join` is no option of `lhpc stack start` (usage error, rc 2)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0, capsys.readouterr()
    assert ("attach_interface", "LoRa r1") in box.node.calls and ("interface_stats",) in box.node.calls
    assert [r["pid"] for r in _member(box, "r1")] == [owner.pid] and _intent(box, "r1") == "r2"
    assert _sections(box) == ["[[LoRa r2]]", "[[LoRa r1]]"] and len(box.spawned) == launched   # S3: nothing launched


def test_a_join_starts_none_of_the_member_radios_ticked_node_clients(box, capsys):
    # a25 B5 F1: nomadnet, lxmd, sideband, meshchat are the reticulum stack's optional parts, ticked per radio
    _owner_up(box)
    (box.root / "config" / "stacks" / "reticulum@r1.toml").write_text(
        'backend = "spi"\nautostart_lxmd = "on"\nautostart_meshchat = "on"\n')   # r1 once ran alone with clients
    launched = len(box.spawned)
    # red-before (22e00f73): the plan starts lxmd and meshchat for r1, a second lxmd is launched
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0, capsys.readouterr()
    out = capsys.readouterr().out
    assert "lxmd" not in out and "meshchat" not in out and len(box.spawned) == launched
    assert _member(box, "r1")


def test_a_join_starts_no_meshchat_by_default_either(box, capsys):
    # MeshChat starts with the stack by default (his word 11-23); a joining radio still starts none (one on 8790).
    _owner_up(box)
    launched = len(box.spawned)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0, capsys.readouterr()
    assert "meshchat" not in capsys.readouterr().out and len(box.spawned) == launched
    assert _member(box, "r1")


def test_an_attach_the_node_does_not_list_is_refused_and_leaves_nothing(box, capsys):
    _owner_up(box)
    box.node.unlisted = {"LoRa r1"}                                 # rc 0, but RNS dropped the interface (plan §1c (a))
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 1
    assert "the node attached LoRa r1 but does not list it" in capsys.readouterr().out
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def _connect_job(box, monkeypatch, rid):
    """The console's Connect as its detached job runs it (`_stack-start reticulum --radio <rid> --join`, tracked by the
    test as the console tracks it): (exit code, the attempt the banner shows)."""
    from lhpc.core import jobresult, jobs, procident
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    log, aid = f"web-start-reticulum-{rid}.log", "c" * 32
    assert jobresult.reserve(box.svc._paths, log, aid, "start", "reticulum", "reticulum", [])
    assert jobs.write_job_marker(box.svc._paths, log, os.getpid(), "reticulum", "start",
                                 ident=procident.proc_identity(os.getpid()), attempt_id=aid)
    rc = cli.main(["_stack-start", "reticulum", "--web-result", log, "--attempt-id", aid, "--radio", rid, "--join"])
    return rc, jobresult.read_one(box.svc._paths, log) or {}


def test_the_consoles_connect_job_joins_the_node(box, monkeypatch):
    owner = _owner_up(box)
    rc, attempt = _connect_job(box, monkeypatch, "r1")
    # red-before (parent): `--join` is no option of `_stack-start` (usage error)
    assert (rc, attempt.get("state")) == (0, "done"), attempt
    assert [r["pid"] for r in _member(box, "r1")] == [owner.pid] and _intent(box, "r1") == "r2"


def test_a_failed_connect_job_leaves_nothing_behind(box, monkeypatch):
    _owner_up(box)
    box.node.unlisted = {"LoRa r1"}                                 # the node drops the attached interface
    rc, attempt = _connect_job(box, monkeypatch, "r1")
    assert (rc, attempt.get("state")) == (1, "failed"), attempt
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_a_refused_connect_job_names_why_in_the_banner_and_starts_nothing(box, monkeypatch):
    launched = len(box.spawned)
    rc, attempt = _connect_job(box, monkeypatch, "r1")             # no node runs
    assert (rc, attempt.get("state"), attempt.get("detail")) == (1, "failed", (
        "Cannot connect reticulum@r1: Reticulum is not running: start it on one radio first (that radio owns the "
        "node)")), attempt
    assert len(box.spawned) == launched and _intent(box, "r1") == ""


def test_a_declined_join_leaves_no_intent_behind(box, monkeypatch, capsys):
    _owner_up(box)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")      # "Apply these changes? [y/N]" answered no
    assert cli.main(["stack", "start", "reticulum@r1", "--join"]) == 0
    assert "Aborted." in capsys.readouterr().out
    # red-before (f26b5fd4): member_of='r2' stays saved, so the next owner start joins r1 anyway
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_ctrl_c_at_the_joins_question_leaves_no_intent_behind(box, monkeypatch):
    def ctrl_c(prompt=""):
        raise KeyboardInterrupt
    _owner_up(box)
    monkeypatch.setattr("builtins.input", ctrl_c)
    assert cli.main(["stack", "start", "reticulum@r1", "--join"]) == 130
    assert _intent(box, "r1") == ""


def test_ctrl_c_right_after_the_joins_save_leaves_no_intent_behind(box, monkeypatch):
    from lhpc.core import reticulum_members
    saved = []

    def ctrl_c_in_the_save(paths, sid, values, **kw):
        real(paths, sid, values, **kw)
        saved.append(values)
        if len(saved) == 1:                                     # not the clean-up's own write
            raise KeyboardInterrupt
    _owner_up(box)
    real = reticulum_members.update_stack_config
    monkeypatch.setattr(reticulum_members, "update_stack_config", ctrl_c_in_the_save)
    assert cli.main(["stack", "start", "reticulum@r1", "--join"]) == 130
    assert saved[0] and _intent(box, "r1") == ""


@pytest.mark.parametrize("how", ["declined", "failed", "failed job"])
def test_a_connect_that_comes_to_nothing_keeps_an_earlier_membership(box, monkeypatch, how):
    # r1 is a member that is not connected: its card offers Connect and Remove, and only Remove takes it off
    from lhpc.core import reticulum_members
    _owner_up(box)
    reticulum_members._save_intent(box.svc, "r1", "r2")
    box.node.unlisted = {"LoRa r1"}                                 # the node drops the attached interface
    if how == "failed job":
        rc = _connect_job(box, monkeypatch, "r1")[0]
    else:
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        rc = cli.main(["stack", "start", "reticulum@r1", "--join", *(["--yes"] if how == "failed" else [])])
    assert rc == (0 if how == "declined" else 1)
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "r2")


def test_a_join_of_the_owners_own_radio_is_refused_and_leaves_the_node_alone(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r2", "--join"]) == 1
    assert _sections(box) == ["[[LoRa r2]]"] and not [c for c in box.node.calls if c[:1] == ("detach_interface",)]


def test_a_section_the_interface_refuses_is_never_written_or_attached(box):
    from lhpc.core import reticulum_members
    _owner_up(box)
    before = (box.root / "state" / "reticulum" / "config").read_text()
    reticulum_members._save_intent(box.svc, "r4", "r2")                  # r4: the stick, the daemon backend
    box.node.check_line = "txpower: above the 868 MHz band cap"
    assert "txpower: above the 868 MHz band cap" in reticulum_members.attach(box.svc, "r2", "r4")
    assert not [c for c in box.node.calls if c[:1] == ("attach_interface",)]
    assert (box.root / "state" / "reticulum" / "config").read_text() == before


def test_an_spi_members_section_never_meets_the_daemon_interfaces_check(box, capsys):
    # RETI-SOCKET (C2): the check is the daemon interface's and refuses every other type. Red-before (666d3661, with
    # the fake refusing as the real tool does): "type: 'LoRaSPIInterface' is not LoRaDaemonInterface", the join fails
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0, capsys.readouterr().out
    assert not [c for c in box.node.calls if c[:1] == ("check",)] and _member(box, "r1")


def test_a_member_stop_detaches_and_never_signals_the_node(box, capsys):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    # red-before (064363de): the member record's stop SIGTERMs the owner's process group
    assert res.ok and owner.poll() is None and ("detach_interface", "LoRa r1") in box.node.calls
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_the_owners_stop_ends_the_memberships(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r2")[0])
    assert res.ok and owner.wait(timeout=10) is not None
    assert (_member(box, "r1"), _intent(box, "r1")) == ([], "")


def test_a_meshchat_stop_on_the_owner_keeps_the_nodes_members(box):
    # red-before (921ca5b0): the owner's MeshChat stop counted as the node's stop: the plan named r1, the apply
    # dropped r1's member record and intent with no detach while rns kept r1 attached
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    plan = _stop(box, "r2", apply=False, target="meshchat")
    assert plan.ok and not [d for d in plan.details if "[also disconnects]" in d], plan.details
    calls = len(box.node.calls)
    res = _stop(box, "r2", target="meshchat")
    assert res.ok, res.summary + "\n".join(res.details)
    assert [r.component for r in res.results] == ["meshchat"] and owner.poll() is None
    assert _member(box, "r1") and _intent(box, "r1") == "r2" and "[[LoRa r1]]" in _sections(box)
    assert box.node.calls[calls:] == [] and "LoRa r1" in box.node.attached        # the node is not asked: it keeps r1


def test_a_start_and_a_meshchat_restart_on_the_owner_pass_with_a_live_member(box):
    # plan v3 F3, red-before (921ca5b0): the one-instance gate counted the member's key and refused the owner's own
    # start: "Reticulum runs on r2. Connect r2 to that node?"
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    r2 = instances.copy_of(box.svc, "reticulum", "r2")[0]
    records = [r["pid"] for r in _member(box, "r1")]
    calls = len(box.node.calls)
    res = box.svc.start("meshchat", apply=True, inst=r2)
    assert "Connect r2" not in res.summary, res.summary
    res = box.svc.restart("meshchat", apply=True, inst=r2)
    assert "Connect r2" not in res.summary, res.summary + "\n".join(res.details)
    assert owner.poll() is None and [r["pid"] for r in _member(box, "r1")] == records and _intent(box, "r1") == "r2"
    assert "[[LoRa r1]]" in _sections(box) and "LoRa r1" in box.node.attached
    assert not [c for c in box.node.calls[calls:] if c[0] in ("detach_interface", "attach_interface")]


def test_a_meshchat_stop_on_a_member_claims_no_disconnect(box):
    # plan v3 C2, red-before (921ca5b0) on the plan leg: `stop meshchat@r1` stops nothing of r1's node link, yet its
    # plan said "[disconnects] r1 from the Reticulum node"
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    plan = _stop(box, "r1", apply=False, target="meshchat")
    assert not [d for d in plan.details if "from the Reticulum node" in d], plan.details
    calls = len(box.node.calls)
    _stop(box, "r1", target="meshchat")
    assert _member(box, "r1") and _intent(box, "r1") == "r2" and "[[LoRa r1]]" in _sections(box)
    assert "LoRa r1" in box.node.attached and not [c for c in box.node.calls[calls:] if c[0] == "detach_interface"]
    whole = _stop(box, "r1", apply=False)                                   # guard: its whole-stack Stop still says it
    assert "  [disconnects] r1 from the Reticulum node (it keeps running)" in whole.details, whole.details


def test_a_third_radios_start_still_asks_to_connect(box):
    # guard (green before and after F3): only the owner's own members are the same node
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = _start(box, "r4")
    assert not res.ok and res.summary.startswith("Reticulum runs on r2. Connect r4 to that node?"), res.summary
    owner.kill()                                 # G1 254 N1: a dead node's member key is exempted for no radio
    owner.wait(timeout=10)
    assert _rm.owner_members(box.svc, "r2") == [] and _member(box, "r1")


@pytest.mark.parametrize("target", ["reticulum", "rns"])
def test_a_stop_of_the_node_on_the_owner_names_and_ends_the_memberships(box, target):
    # regression guard: the whole-stack Stop and `stop rns` take the node, so they still end its memberships
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    plan = _stop(box, "r2", apply=False, target=target)
    assert "  [also disconnects] reticulum@r1: a radio of this node" in plan.details, plan.details
    res = _stop(box, "r2", target=target)
    assert res.ok and owner.wait(timeout=10) is not None and (_member(box, "r1"), _intent(box, "r1")) == ([], "")


def test_no_generic_stop_or_kill_signals_through_a_member_record(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    life, rns = box.svc._lifecycle(), box.svc.stack("reticulum").component("rns")
    cr = life.stop(rns, rid="r1")                                    # a member's record alone
    # red-before (064363de): STOPPED, the owner's process group signalled
    assert cr.outcome is Outcome.MANUAL_REQUIRED and owner.poll() is None and _member(box, "r1")
    res = kill.kill(box.svc, "reticulum@r1", apply=True)
    assert not res.ok and "member of the node on r2" in res.summary and owner.poll() is None
    cr = life.stop(rns)                                              # the rollback's form: no radio, owner + member
    assert cr.outcome is Outcome.STOPPED and owner.wait(timeout=10) is not None and _member(box, "r1") == []


def test_every_owner_start_reconciles_its_members_and_a_failed_one_never_fails_it(box, tmp_path):
    radios_fixture.reticulum_backend(tmp_path, [])                  # (the dir)
    (tmp_path / "config" / "stacks" / "reticulum@r1.toml").write_text('backend = "spi"\nmember_of = "r2"\n')
    (tmp_path / "config" / "stacks" / "reticulum@r4.toml").write_text(
        'member_of = "r2"\nfile_ifac_netname = "labnet"\n')         # IFAC without its passphrase: the interface refuses r4
    box.node.refuse_attach = {"LoRa r1"}
    res = _start(box, "r2")
    # red-before (064363de): no member is attached at an owner start
    assert res.ok, res.summary
    text = "\n".join(res.details)
    assert "[member] r1: not connected — the node did not attach LoRa r1" in text
    assert "[member] r4: not connected — " in text and "passphrase" in text          # a25 B3 N1 / B5 C4
    assert (_member(box, "r1"), _member(box, "r4"), _intent(box, "r1"), _intent(box, "r4")) == ([], [], "r2", "r2")
    box.node.refuse_attach = set()
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0     # its [Connect] retries it
    assert [r["rid"] for r in _member(box, "r1")] == ["r1"]


def test_a_members_own_internet_rows_are_never_judged(box):
    # only the owner's Internet interface is in the node's config: a member's half one leaves neither its section nor the node out
    half = 'file_internet_enabled = "yes"\n'
    (box.root / "config" / "stacks" / "reticulum@r4.toml").write_text('member_of = "r2"\n' + half)
    r2 = instances.copy_of(box.svc, "reticulum", "r2")[0]
    assert {w.status for w in box.svc.write_config_files("reticulum", inst=r2)} == {"written"}
    with (box.root / "config" / "stacks" / "reticulum@r2.toml").open("a") as f:
        f.write(half)
    assert "failed" in {w.status for w in box.svc.write_config_files("reticulum", inst=r2)}


@pytest.mark.parametrize(("rid", "text", "joins"), [("r1", "", False), ("r4", "5 %", False), ("r4", "", True)])
def test_a_members_unusable_airtime_limit_leaves_that_member_out_and_is_named(box, rid, text, joins):
    """r1 is on the direct driver, r4 on the daemon: its interface takes an empty limit as its own default."""
    with (box.root / "config" / "stacks" / f"reticulum@{rid}.toml").open("a") as f:
        f.write(f'member_of = "r2"\nfile_airtime_limit_long = "{text}"\n')
    res = _start(box, "r2")
    assert res.ok and _sections(box) == ["[[LoRa r2]]"] + [f"[[LoRa {rid}]]"] * joins
    assert joins or any(rid in d and "airtime_limit_long" in d for d in res.details), res.details


def test_a_live_daemon_members_settings_the_interface_refuses_are_never_saved_or_reloaded(box):
    # save_refusal on the daemon member r4 (the check is the daemon interface's; the spi member's reload is below)
    from lhpc.core import reticulum_members
    _owner_up(box)
    reticulum_members._save_intent(box.svc, "r4", "r2")
    assert reticulum_members.attach(box.svc, "r2", "r4") == ""
    r4 = instances.copy_of(box.svc, "reticulum", "r4")[0]
    store = box.root / "config" / "stacks" / "reticulum@r4.toml"
    before, calls = store.read_text(), len(box.node.calls)
    box.node.check_line = "airtime_limit_short: 0-25 % on 868"
    res = box.svc.save_config("reticulum", {"file_airtime_limit_short": "30.0"}, inst=r4)
    # red-before (064363de): saved, nothing checked, nothing reloaded
    assert not res.ok and "the interface would refuse these settings: airtime_limit_short" in " ".join(res.details)
    assert box.node.calls[calls:][-1][0] == "check" and re.search(r"airtime_limit_short\s*=\s*30", box.node.calls[-1][1])
    assert store.read_text() == before and not [c for c in box.node.calls[calls:] if c[:1] == ("reload_interface",)]


def test_an_rf_log_change_for_every_stack_asks_the_running_node_with_the_config_lock_free(box):
    """The node may take 20 s for a call: another command gets the config lock in that time."""
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    asked, rpc = [], box.node._rpc

    def _rpc(*call):
        with cfgmod.config_lock(box.svc.paths, 0):
            asked.append((call, box.svc._holds_config_exclusive()))
        return rpc(*call)
    box.node._rpc = _rpc
    res = box.svc.set_rflog_all("off")
    assert res.ok and (("reload_interface", "LoRa r1"), False) in asked and not any(held for _, held in asked)


def test_a_live_members_settings_are_checked_first_and_reloaded_live(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    r1 = instances.copy_of(box.svc, "reticulum", "r1")[0]
    # (the check-first refusal is the daemon interface's: test_a_section_the_interface_refuses_..., the panel test)
    res = box.svc.save_config("reticulum", {"file_frequency": "434000000"}, inst=r1)
    # red-before (064363de): saved, nothing reloaded
    assert res.ok and ("reload_interface", "LoRa r1") in box.node.calls and "[member] r1: reloaded live" in "\n".join(res.details)
    box.node.refuse_reload = {"LoRa r1"}
    res = box.svc.save_config("reticulum", {"file_frequency": "434100000"}, inst=r1)
    text = "\n".join(res.details)
    assert res.ok and "not connected: neither the new settings (refused: Could not reload interface LoRa r1)" in text, text
    # red-before (ea51424b): only the record goes, the refused interface is never detached (plan v25 §9.2)
    assert ("detach_interface", "LoRa r1") in box.node.calls and "LoRa r1 is gone from the node" in text
    assert _member(box, "r1") == [] and _intent(box, "r1") == "r2"


@contextlib.contextmanager
def _another_operation(box, monkeypatch, op, rid):
    """`op` on reticulum@`rid` holds its locks in another thread; this one waits only briefly for them."""
    held, done = threading.Event(), threading.Event()

    def hold():
        with box.svc._lifecycle_guard(op, "reticulum", "", inst=commands.Instance(rid)):
            held.set()
            done.wait(60)
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.2)
    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(60)
        yield
    finally:
        done.set()
        thread.join()


@pytest.mark.parametrize("op, rid", [("stop", "r2"), ("start", "r4")])
def test_a_live_members_save_leaves_the_node_alone_while_a_start_or_stop_runs(box, monkeypatch, op, rid):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    r1, config, calls = instances.copy_of(box.svc, "reticulum", "r1")[0], _rm._node_file(box.svc), len(box.node.calls)
    before = config.stat().st_ino
    with _another_operation(box, monkeypatch, op, rid):
        res = box.svc.save_config("reticulum", {"file_frequency": "434000000"}, inst=r1)
        assert res.ok and re.search(r"\[member\] r1: saved, not reloaded .*busy", "\n".join(res.details)), res.details
        assert config.stat().st_ino == before and not [c for c in box.node.calls[calls:] if c[0] == "reload_interface"]
    res = box.svc.save_config("reticulum", {"file_frequency": "434100000"}, inst=r1)
    assert res.ok and ("reload_interface", "LoRa r1") in box.node.calls[calls:], res.details


def _section_left(box):
    """r1's section in the node's config, as an earlier join that failed left it: disabled, no record, no membership."""
    _owner_up(box)
    _rm._save_intent(box.svc, "r1", "r2")
    _rm._write_block(box.svc, "r1", _rm._block(box.svc, "r2", "r1")[0])
    _rm._save_intent(box.svc, "r1", "")
    assert (_sections(box), _member(box, "r1")) == (["[[LoRa r2]]", "[[LoRa r1]]"], [])


@pytest.mark.parametrize("left", [False, True], ids=["no section", "a section an earlier join left"])
def test_a_connect_refused_as_busy_never_writes_the_nodes_config(box, monkeypatch, left):
    _section_left(box) if left else _owner_up(box)
    sections, config = _sections(box), _rm._node_file(box.svc)
    before = config.stat().st_ino                      # every write of the file is a new file
    with _another_operation(box, monkeypatch, "start", "r4"):
        assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 1
        assert config.stat().st_ino == before
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (sections, [], "")
    assert "enabled = no" in _rm.reticulum_node.section_text(config.read_text(), "r1") or not left


@pytest.mark.parametrize("step, joined", [("connect", True), ("stop", False), ("node restart", False)])
def test_a_section_left_in_the_nodes_config_joins_or_goes_with_the_next_step(box, step, joined):
    _section_left(box)
    if step == "connect":
        assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    else:
        act, rid = (box.svc.stop, "r1") if step == "stop" else (box.svc.restart, "r2")
        res = act("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", rid)[0])
        assert res.ok, res.summary + "\n".join(res.details)
    assert _sections(box) == ["[[LoRa r2]]"] + ["[[LoRa r1]]"] * joined
    assert (len(_member(box, "r1")), _intent(box, "r1")) == (joined, "r2" if joined else "")


def _node_takes_r4(box, how):
    """What brings r4's saved values to the running node: a Connect, the node's restart with r4 saved as its member, and a save
    of r4's settings while it is connected."""
    r2, r4 = (instances.copy_of(box.svc, "reticulum", r)[0] for r in ("r2", "r4"))
    _owner_up(box)
    if how != "connect":
        assert _rm.save_join(box.svc, "reticulum", r4)[0]
    if how == "save":
        assert _rm.attach(box.svc, "r2", "r4") == ""
    return {"connect": lambda: cli.main(["stack", "start", "reticulum@r4", "--join", "--yes"]),
            "node restart": lambda: box.svc.restart("reticulum", apply=True, inst=r2),
            "save": lambda: box.svc.save_config("reticulum", {"file_frequency": "869000000"}, inst=r4)}[how]


def _r4_calls(box):
    return [c for c in box.node.calls if c[0] in ("attach_interface", "reload_interface") and c[1] == "LoRa r4"]


@pytest.mark.parametrize("how, step", [("connect", "attach"), ("node restart", "attach"), ("save", "reload")])
def test_a_live_set_is_refused_while_the_node_takes_the_radios_values(box, monkeypatch, how, step):
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.0)
    monkeypatch.setattr(ControllerService, "_ensure_daemon", lambda self, *a, **k: ([], True, ""))      # r4's daemon runs
    act, real, said = _node_takes_r4(box, how), getattr(_rm, step), []

    def taken(*a, **k):
        with ThreadPoolExecutor(1) as other:
            said.append(other.submit(box.svc.daemon_set, "r4", "SF", "9", apply=True).result().details[0])
        return real(*a, **k)
    monkeypatch.setattr(_rm, step, taken)
    before = _r4_calls(box)
    act()
    assert len(said) == 1 and "radio r4 is busy" in said[0], said
    assert _r4_calls(box) != before                                                           # it did go to the node


@pytest.mark.parametrize("how", ["connect", "node restart", "save"])
def test_the_node_does_not_take_the_radios_values_while_a_live_set_waits(box, monkeypatch, capsys, how):
    monkeypatch.setattr(ControllerService, "_SELF_LOCK_WAIT_S", 0.0)
    monkeypatch.setattr(ControllerService, "_ensure_daemon", lambda self, *a, **k: ([], True, ""))
    act, meanwhile = _node_takes_r4(box, how), []
    before = _r4_calls(box)

    def answer(*_a, **_k):
        with ThreadPoolExecutor(1) as other:
            res = other.submit(act).result()
        said = "".join(capsys.readouterr()) if how == "connect" else "\n".join([res.summary, *res.details])
        assert "busy" in said, said
        meanwhile.append(_r4_calls(box))
        return True, True, ""
    monkeypatch.setattr(daemon_control, "apply_set", answer)
    assert box.svc.daemon_set("r4", "SF", "9", apply=True).ok
    assert meanwhile == [before]


@pytest.mark.parametrize("joins, lock", [(True, "held until the restart ends"), (True, "held for longer"),
                                         (False, "held for longer")])
def test_a_connect_refused_while_the_node_restarts_keeps_the_membership(box, monkeypatch, joins, lock):
    """The restart holds the config lock and joins r4 (or has not yet) from the membership its Connect saved, while that
    Connect is refused."""
    _owner_up(box)
    assert _rm.save_join(box.svc, "reticulum", commands.Instance("r4"))[0]
    real = cfgmod.config_lock

    @contextlib.contextmanager
    def config_lock(paths, *args):
        if joins:
            assert _rm.attach(box.svc, "r2", "r4") == ""
        if lock == "held for longer":
            raise cfgmod.ConfigLockBusy("config is busy")
        with real(paths):
            yield
    for module in (cfgmod, _rm):
        monkeypatch.setattr(module, "config_lock", config_lock, raising=False)
    config = _rm._node_file(box.svc)
    before = config.stat().st_ino
    with _another_operation(box, monkeypatch, "restart", "r2"):
        _rm.drop_join(box.svc, commands.Instance("r4"), "")
    assert joins or config.stat().st_ino == before
    assert (len(_member(box, "r4")), _intent(box, "r4")) == (joins, "r2")


def test_a_member_record_is_no_boot_restore_item_of_its_own(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    evidence = box.svc._classify_boot_evidence("another-boot")[0]
    # red-before (064363de): the member's record is its own item (reticulum@r1), refused at restore
    assert sorted((e.stack, e.rid) for e in evidence if e.stack == "reticulum") == [("reticulum", "r2")]


def test_a_failed_join_releases_the_daemon_band_it_brought_up(tmp_path):
    # a25 C2: the join's rns step failed after its daemon band started; the node's own record (another radio's) keeps
    # no member's daemon up. Called as test_process_ownership's roll-back tests call it (a start cannot arrange this).
    # red-before (064363de): TypeError (no `joined`); before B5 the owner's record held the band: BLOCKED, left running
    import types

    from lhpc.core.outcomes import CompResult
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    order = [(types.SimpleNamespace(id="rns"), types.SimpleNamespace(id=c)) for c in ("loraham-daemon", "rns")]

    class Life:
        stopped = []

        def stop(self, c, band="", rid=None):
            self.stopped.append((c.id, band))
            return CompResult(component=c.id, action="stop", outcome=Outcome.STOPPED, summary="stopped")

        def owned_records(self, cid, rid=None):
            return [{"component": cid, "rid": "r2"}] if cid == "rns" and rid in (None, "r2") else []
    results = [CompResult(component="loraham-daemon", action="start", outcome=Outcome.VERIFIED),
               CompResult(component="rns", action="start", outcome=Outcome.BLOCKED, summary="not connected")]
    life = Life()
    svc._roll_back_start(life, order, results, "", {"868"}, "r4")
    assert life.stopped == [("loraham-daemon", "868")]


# ---- the cards (B6 design note v1 C1-C4) ----------------------------------------------------------------------------

def _home(box, web):
    client = web(service_factory=lambda: box.svc)
    return client, client.get("/", headers={"Host": "localhost:8443"}).get_data(as_text=True)


def _running_on(html, rid):
    """The text of radio `rid`'s "Running on" line."""
    head = html.split(f'id="runon-{rid}"', 1)[1].split("</h3>", 1)[0].split("<h3>", 1)[1]
    return " ".join(head.split())


def _forms(html, target):
    """[(op, button)] of the rendered forms posting `target`."""
    return re.findall(rf'name="op" value="([a-z]+)">\s*<input type="hidden" name="target" value="{re.escape(target)}">'
                      r'.*?<button type="submit">([^<]+)</button>', html, re.S)


def test_a_connected_radios_card_shows_its_node_and_disconnect(box, web):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    _c, html = _home(box, web)
    # red-before (f4ff210c): r1 has no card (the one-node stack gives Home its owner only)
    assert "Connected to the Reticulum node on r2" in html
    assert ("stop", "Disconnect") in _forms(html, "reticulum@r1")
    assert _running_on(html, "r1") == "Running on r1 Reticulum (RNS)"         # a connected member is named
    box.node.attached.discard("LoRa r1")                                     # the record stays, the node lost it
    _c, html = _home(box, web)
    assert "Not connected — not attached — see the Reticulum log" in html   # live = the record AND the node's list
    assert _running_on(html, "r1") == "Running on r1"                        # not connected: not named


def test_a_not_connected_radios_card_names_why_and_offers_connect_and_remove(box, web):
    _owner_up(box)
    (box.root / "config" / "stacks" / "reticulum@r1.toml").write_text('backend = "spi"\nmember_of = "r2"\n')
    _c, html = _home(box, web)
    # red-before (f4ff210c): no card, no reason
    assert "Not connected — not attached — see the Reticulum log" in html
    assert _forms(html, "reticulum@r1") == [("join", "Connect"), ("stop", "Remove")]
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    assert res.ok and "r1 removed from the Reticulum node (it was not connected)" in " ".join(res.details)   # C3
    assert _intent(box, "r1") == "" and not [c for c in box.node.calls if c[:1] == ("detach_interface",)]


def test_a_member_less_box_never_asks_the_node(box, web):
    _owner_up(box)
    before = box.node.calls.count(("interface_stats",))
    _home(box, web)
    assert box.node.calls.count(("interface_stats",)) == before                           # a25 B6 C1


def test_with_the_node_down_the_card_says_so(box, web):
    (box.root / "config" / "stacks" / "reticulum@r1.toml").write_text('backend = "spi"\nmember_of = "r2"\n')
    _c, html = _home(box, web)
    assert "Not connected — the node on r2 is not running" in html


def test_one_node_answer_serves_every_card_of_a_page(box, web):
    _owner_up(box)
    stores = {"r1": 'backend = "spi"\nmember_of = "r2"\n', "r4": 'member_of = "r2"\n'}
    for rid, text in stores.items():
        (box.root / "config" / "stacks" / f"reticulum@{rid}.toml").write_text(text)
    before = box.node.calls.count(("interface_stats",))
    _c, html = _home(box, web)
    assert box.node.calls.count(("interface_stats",)) - before == 1                       # a25 B5 N1: once per request
    assert "Not connected — daemon@r4 is not ready" in html                  # r4 on the daemon backend, no daemon


def test_a_web_start_of_another_radio_asks_connect_and_the_owners_stop_names_its_members(box, web, csrf):
    _owner_up(box)
    client = web(service_factory=lambda: box.svc)
    page = client.post("/action", data={"_csrf": csrf(client), "op": "start", "target": "reticulum@r1"}).get_data(as_text=True)
    # red-before (f4ff210c): a flash of the refusal, no Connect
    assert 'name="op" value="join"' in page and "Connect r1 to that node?" in page \
        and "Restart MeshChat afterwards to see r1 in its interfaces." in page
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    page = client.post("/action", data={"_csrf": csrf(client), "op": "stop", "target": "reticulum@r2"}).get_data(as_text=True)
    assert "[also disconnects] reticulum@r1: a radio of this node" in page
    res = box.svc.stop("reticulum", inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    assert "[removes]" not in " ".join(res.details) and "[disconnects] r1 from the Reticulum node" in " ".join(res.details)


def test_the_web_stop_of_the_owners_meshchat_names_no_member(box, web, csrf):
    # red-before (921ca5b0): the confirm of a MeshChat Stop on the owner listed r1 as disconnected
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    client = web(service_factory=lambda: box.svc)
    page = client.post("/action", data={"_csrf": csrf(client), "op": "stop", "target": "meshchat@r2"}).get_data(as_text=True)
    assert "[stop] meshchat" in page and "[also disconnects]" not in page


def test_the_dashboard_signature_follows_the_members_without_asking_the_node(box):
    _owner_up(box)
    (box.root / "config" / "stacks" / "reticulum@r1.toml").write_text('backend = "spi"\nmember_of = "r2"\n')
    box.svc.invalidate_snapshot()
    sig, calls = box.svc.dash_signature(), len(box.node.calls)
    assert box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0]).ok   # Remove
    box.svc.invalidate_snapshot()
    # red-before (f4ff210c): the signature does not change when an intent goes (the page would not reload)
    assert box.svc.dash_signature() != sig and not [c for c in box.node.calls[calls:] if c == ("interface_stats",)]


# ---- restart once per node (B7) ---------------------------------------------------------------------------------------

def test_an_owner_restart_restarts_the_node_once_and_its_members_come_back(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    launched = len(box.spawned)
    res = box.svc.restart("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r2")[0])
    # red-before (bbaf96b6): the restart's stop ended the memberships: r1 not back, its intent gone
    assert res.ok, res.summary + "\n".join(res.details)
    assert owner.wait(timeout=10) is not None and len(box.spawned) == launched + 1      # one node launch, no member's
    assert [r["pid"] for r in _member(box, "r1")] == [box.spawned[-1].pid] and _intent(box, "r1") == "r2"


def test_a_member_restart_rejoins_the_node(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = box.svc.restart("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    # red-before (bbaf96b6): its stop cleared the intent, so its start was the Connect offer (refused)
    assert res.ok, res.summary + "\n".join(res.details)
    assert owner.poll() is None and _member(box, "r1") and _intent(box, "r1") == "r2"


class _Daemons(dict):
    """The CONF sockets of the live daemons the box launched, but not of those in `lost`: path -> READY."""

    def __init__(self, box):
        super().__init__()
        self.box, self.lost = box, set()

    def live(self, rid):
        return {p.pid for p in self.box.spawned if p.poll() is None and "--id" in p.argv
                and p.argv[p.argv.index("--id") + 1] == rid}

    def get(self, path, default=None):
        for rid in ("r1", "r2"):
            if path == f"/fake/state/loraham/loraconf-{rid}.sock" and self.live(rid) - self.lost:
                return f"STATUS ID={rid} BOUND=- RADIO=READY TXMODE=MANAGED\n".encode()
        return default


def test_a_restart_of_each_radio_renews_the_node_whose_daemons_lost_their_sockets(box, monkeypatch):
    # an update moved the sockets under a node on r1 with r2 as its member: each radio's restart renews its own daemon.
    # red before: the first restart's start refused ("still holds the radio")
    radios_fixture.reticulum_backend(box.root, ["r1", "r2"], value="daemon")
    with (box.root / "config" / "stacks" / "reticulum@r1.toml").open("a") as f:
        f.write('autostart_meshchat = "off"\n')
    monkeypatch.setattr(Lifecycle, "OBSERVE_TIMEOUT_S", 0.0)
    daemons = box.fake.unix_replies = _Daemons(box)
    monkeypatch.setattr(box.fake, "cmdlines", lambda: {p.pid: p.argv for p in box.spawned if p.poll() is None})
    box.node.attached = {"LoRa r1"}
    res = _start(box, "r1")
    assert res.ok, res.summary + "\n".join(res.details)
    assert cli.main(["stack", "start", "reticulum@r2", "--join", "--yes"]) == 0
    (old1,), (old2,) = daemons.live("r1"), daemons.live("r2")
    daemons.lost = {old1, old2}
    assert cli.main(["stack", "restart", "reticulum@r1", "--yes"]) == 0
    (new1,) = daemons.live("r1")
    assert new1 != old1 and daemons.live("r2") == {old2}
    assert cli.main(["stack", "restart", "reticulum@r2", "--yes"]) == 0
    (new2,) = daemons.live("r2")
    assert new2 != old2 and daemons.live("r1") == {new1}
    assert _member(box, "r2") and _intent(box, "r2") == "r1"
    node = (box.root / "state" / "reticulum" / "config").read_text()
    for rid in ("r1", "r2"):
        (block,) = re.findall(rf"^ *\[\[LoRa {rid}\]\]\n(.*?)(?=^ *\[|\Z)", node, re.M | re.S)
        assert re.findall(r"^ *(conf|data)_socket = (.+)$", block, re.M) == [
            ("conf", f"{box.root}/state/loraham/loraconf-{rid}.sock"), ("data", f"{box.root}/state/loraham/loraf-{rid}.sock")]
    assert len(re.findall(r"^\s*\w*_socket\s*=", node, re.M)) == 4       # no socket row outside the two sections


def test_a_member_restart_starts_no_meshchat_by_default_either(box):
    # MeshChat is selected by default (his word 11-23); a joining radio's restart still starts none (the owner's on 8790).
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    launched = len(box.spawned)
    res = box.svc.restart("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    assert res.ok and not any("meshchat" in d for d in res.details), res.summary + "\n".join(res.details)
    assert len(box.spawned) == launched


# ---- the daemon panel of a node radio (plan v22 §8.3 B2b) -------------------------------------------------------------

def test_a_joined_radios_panel_save_is_checked_first_and_reloads_it_live(box):
    from lhpc.core import radio_start, reticulum_members
    _owner_up(box)
    reticulum_members._save_intent(box.svc, "r4", "r2")
    assert reticulum_members.attach(box.svc, "r2", "r4") == ""          # the join's rns step (r4's daemon: not here)
    box.node.check_line = "txpower: above the 868 MHz band cap"
    res = box.svc.save_daemon_params("reticulum", {"POWER": "13"}, rid="r4")
    # red-before (da24e83c): saved unchecked, nothing reloaded (the interface keeps its start-time section)
    assert not res.ok and "the interface would refuse these settings: txpower" in res.summary, res.summary
    assert box.node.calls[-1][0] == "check" and re.search(r"txpower\s*=\s*13\b", box.node.calls[-1][1])
    assert "POWER" not in radio_start.instance_dp(box.svc, "reticulum", "r4")
    box.node.check_line, calls = "", len(box.node.calls)
    res = box.svc.save_daemon_params("reticulum", {"POWER": "12"}, rid="r4")
    assert res.ok and "r4: reloaded live" in res.summary and ("reload_interface", "LoRa r4") in box.node.calls[calls:]
    assert box.svc.restart_required("reticulum@r4") is None and _member(box, "r4")


# ---- row 218 fold (plan v25 §9): an unanswered interface list is not "gone" --------------------------------------

def test_a_member_stop_the_node_does_not_answer_about_is_refused_and_keeps_it(box, capsys):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    box.node.j_down = True
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    # red-before (ea51424b): stopped, no --detach asked, block + record + intent gone while the node may still run r1
    assert not res.ok and "did not detach LoRa r1 (the node does not answer)" in "\n".join(res.details), res.details
    assert ("detach_interface", "LoRa r1") in box.node.calls
    assert (_sections(box), len(_member(box, "r1")), _intent(box, "r1")) == (["[[LoRa r2]]", "[[LoRa r1]]"], 1, "r2")
    box.node.j_down = False
    assert box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0]).ok
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_a_member_of_a_node_that_is_gone_is_removed_without_asking_it(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    owner.terminate()
    owner.wait(timeout=10)
    calls = len(box.node.calls)
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0])
    # red-before (ea51424b): the dead node is asked (`-j`, `--detach`) for a member it can no longer hold
    assert res.ok and box.node.calls[calls:] == []
    assert (_member(box, "r1"), _intent(box, "r1")) == ([], "")


def test_an_attach_the_node_does_not_confirm_is_detached_and_stays_tracked(box, capsys):
    _owner_up(box)
    box.node.j_down_after = {"attach_interface"}                # attached (rc 0), then the interface list no longer answers
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 1
    out = capsys.readouterr().out
    # red-before (ea51424b): the block removed without a --detach, no record, the intent dropped: r1 abandoned live
    # row 220 B1: the attach succeeded, only its confirmation is missing
    assert "not verified: the node attached LoRa r1 but does not answer whether it runs" in out, out
    assert "it may still be live and stays tracked" in out
    assert "did not attach" not in out
    assert ("detach_interface", "LoRa r1") in box.node.calls
    assert (_sections(box), len(_member(box, "r1")), _intent(box, "r1")) == (["[[LoRa r2]]", "[[LoRa r1]]"], 1, "r2")
    box.node.j_down, box.node.j_down_after = False, set()           # the node answers again: its [Connect] ...
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0, capsys.readouterr()
    assert len(_member(box, "r1")) == 1                             # ... keeps the one record (plan v25 §9.2)
    assert box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0]).ok   # Remove
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_a_reload_the_node_does_not_confirm_keeps_the_member_record(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    r1 = instances.copy_of(box.svc, "reticulum", "r1")[0]
    box.node.j_down = True                                          # both reloads rc 0, neither confirmed
    res = box.svc.save_config("reticulum", {"file_frequency": "434100000"}, inst=r1)
    text = "\n".join(res.details)
    # red-before (ea51424b): the record removed although the interface may run (both reloads succeeded)
    # row 220 B2: both reloads succeeded (rc 0), neither is confirmed: nothing was refused, the state is not known
    assert res.ok and "not verified: neither the new settings (reloaded, the node does not answer whether it runs)" in text
    assert "it may still be live and stays tracked" in text and "refused" not in text and "not connected" not in text, text
    assert len(_member(box, "r1")) == 1 and _intent(box, "r1") == "r2"


def test_the_owners_stop_clears_the_intent_of_a_radio_that_may_not_start_now(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    radios_fixture.write(box.root, tuple(dataclasses.replace(r, enabled=False) if r.id == "r1" else r
                                         for r in (*radios_fixture.RADIOS, PINE)))   # r1 disabled after its Connect
    res = box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r2")[0])
    # red-before (ea51424b): r1 keeps member_of = "r2" (not eligible, not cleared): its own start refused for good
    assert res.ok and _intent(box, "r1") == ""


def test_a_node_started_again_after_a_crash_keeps_one_member_record_on_its_new_process(box):
    old = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    old.kill()                                                       # the node crashed: no Stop, its records stay
    old.wait(timeout=10)
    new = _owner_up(box)                                             # its start reconciles r1 (plan v25 §9.2)
    assert [r["pid"] for r in _member(box, "r1")] == [new.pid]


def test_a_remove_takes_every_member_record_of_the_radio(box):
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    life, stk = box.svc._lifecycle(), box.svc.stack("reticulum")
    assert life.record_launch(stk, stk.component("rns"), owner.pid, band="868",
                              extra={"rid": "r1", "member_of": "r2"})            # a second one, however it came
    assert len(_member(box, "r1")) == 2
    assert box.svc.stop("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r1")[0]).ok
    # red-before (b602baa8): the first record goes, the second stays (a25 F218 N1)
    assert _member(box, "r1") == []


def test_an_attach_the_node_confirms_only_after_its_teardown_says_it_is_gone(box, capsys):
    _owner_up(box)
    box.node.j_miss_after = {"attach_interface": 1}            # attached (rc 0), the verifying interface list unanswered once
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 1
    out = capsys.readouterr().out
    # red-before (a8c5bd67): "did not attach" although the attach succeeded (row 220 B1)
    # a25 F220 N1: "is gone from the node" (the teardown's own interface list may answer without it: no detach needed)
    assert "not connected: the node attached LoRa r1 but does not answer whether it runs; LoRa r1 is gone from the node" in out
    assert ("detach_interface", "LoRa r1") in box.node.calls
    assert (_sections(box), _member(box, "r1"), _intent(box, "r1")) == (["[[LoRa r2]]"], [], "")


def test_an_owner_starts_reconcile_says_not_verified_while_its_member_stays_tracked(box, tmp_path):
    radios_fixture.reticulum_backend(tmp_path, [])                  # (the dir)
    (tmp_path / "config" / "stacks" / "reticulum@r1.toml").write_text('backend = "spi"\nmember_of = "r2"\n')
    box.node.j_down_after = {"attach_interface"}                # the reconcile's attach: rc 0, then the interface list unanswered
    res = _start(box, "r2")
    text = "\n".join(res.details)
    # a25 F220 N2: the reconcile line follows the facts (record kept -> "not verified"), never a fixed "not connected"
    assert res.ok and "[member] r1: not verified — the node attached LoRa r1 but does not answer whether it runs" in text, text
    assert len(_member(box, "r1")) == 1 and _intent(box, "r1") == "r2"


def test_a_member_radio_below_reticulums_power_floor_is_left_out_and_the_owner_starts(box):
    # plan RETI-POWER v2 §3b / a25 N3: refused, never raised to 2 (that would send above the radio's POWER)
    radios_fixture.write(box.root, (*radios_fixture.RADIOS, dataclasses.replace(PINE, dp=(("POWER", "1"),))))
    (box.root / "config" / "stacks" / "reticulum@r4.toml").write_text('member_of = "r2"\n')
    res = _start(box, "r2")
    assert res.ok, res.summary
    # red-before (93419bfe): r4 attached at its profile's 14, the radio's POWER 1 unseen
    assert "[member] r4: not connected — r4's POWER 1 dBm is below Reticulum's minimum 2 dBm" in "\n".join(res.details)
    assert _member(box, "r4") == [] and "[[LoRa r4]]" not in _sections(box)


# ---- a member's leave (PLAN-RETI-MEMBER-LEAVE v2): only what its start ran, the owner's clients untouched --------------

def _owners_meshchat_up(box):
    """The owner's MeshChat on its one fixed address (the manifest's 127.0.0.1:8790), up as the node runs it."""
    from lhpc.core.probes.backends import Listener
    box.svc._system.procfs.listeners.append(Listener(family="ipv4", ip="127.0.0.1", port=8790, inode=8790))


def _stop(box, rid, apply=True, target="reticulum"):
    return box.svc.stop(target, apply=apply, inst=instances.copy_of(box.svc, "reticulum", rid)[0])


def test_a_member_stop_with_the_owners_meshchat_up_detaches_and_checks_no_client(box):
    # red-before (e14cf5be, R-P6 run 4 13-leave.txt): the member's stop took meshchat too, met the owner's MeshChat on
    # 8790: ENDPOINT_STILL_PRESENT, rc 1 "NOT fully verified"
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    _owners_meshchat_up(box)
    res = _stop(box, "r1")
    assert res.ok, res.summary + "\n".join(res.details)
    assert [r.component for r in res.results] == ["rns"] and owner.poll() is None and ("detach_interface", "LoRa r1") in box.node.calls
    assert not [d for d in res.details if "[kept]" in d] and _member(box, "r1") == []


def _release_spy(monkeypatch, other=None):
    """The daemon's own stop recorded, not run: [(band, rid)]; the daemon reachable, `other` a stack on r4's daemon."""
    import types

    from lhpc.core.service_base import ActionResult
    released, real_stop, real_insts = [], ControllerService.stop, instances.running_insts

    def stop(self, target, apply=False, *a, **kw):
        if kw.get("band"):
            released.append((kw["band"], getattr(kw.get("inst"), "rid", "")))
            return ActionResult(True, "stopped")
        return real_stop(self, target, apply, *a, **kw)
    monkeypatch.setattr(ControllerService, "stop", stop)
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": types.SimpleNamespace(reachable=True))
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, sid, bands=None: [other] if other else [])
    monkeypatch.setattr(instances, "running_insts", lambda svc, d: [types.SimpleNamespace(rid="r4")] if d == other
                        else real_insts(svc, d))
    return released


@pytest.mark.parametrize("other, want", [(None, [("868", "r4")]), ("kiss", [])])
def test_a_daemon_member_of_an_spi_node_releases_its_daemon_band_unless_another_stack_needs_it(box, monkeypatch, other,
                                                                                                want):
    # red-before (e14cf5be): own_ok False (the owner's MeshChat on 8790), the release never asked (R-P6, by ps);
    # (bcc00c75, GAP-A): the release read the node's running backend, the spi owner's: no daemon dependency, nothing.
    # G1 row 242: a stack still on r4's daemon keeps it.
    from lhpc.core import reticulum_members
    _owner_up(box)
    reticulum_members._save_intent(box.svc, "r4", "r2")
    assert reticulum_members.attach(box.svc, "r2", "r4") == ""
    _owners_meshchat_up(box)
    released = _release_spy(monkeypatch, other)
    res = _stop(box, "r4")
    assert res.ok, res.summary + "\n".join(res.details)
    assert released == want


def test_an_spi_members_stop_releases_no_daemon_band(box, monkeypatch):
    # Part 3: an instance releases by its own radio's backend; r1 runs spi
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    released = _release_spy(monkeypatch)
    res = _stop(box, "r1")
    assert res.ok and released == [], (res.details, released)


def _node_bytes(box):
    return (box.root / "state" / "reticulum" / "config").read_bytes()


def test_a_never_joined_radios_stop_while_the_node_runs_elsewhere_leaves_as_a_member(box):
    # red-before (bcc00c75, GAP-B): the generic path met the owner's MeshChat on 8790: not verified, every time
    owner = _owner_up(box)
    _owners_meshchat_up(box)
    node, calls = _node_bytes(box), len(box.node.calls)
    res = _stop(box, "r1")
    assert res.ok, res.summary + "\n".join(res.details)
    assert [(r.component, r.summary) for r in res.results] == [
        ("rns", "r1 removed from the Reticulum node (it was not connected)")]
    assert owner.poll() is None and _node_bytes(box) == node and ("detach_interface", "LoRa r1") not in box.node.calls[calls:]


def test_a_left_radios_stop_again_leaves_as_a_member(box):
    # red-before (bcc00c75, GAP-B): after its leave r1 is no member: its second Stop took the generic path, not verified
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    _owners_meshchat_up(box)
    assert _stop(box, "r1").ok
    res = _stop(box, "r1")
    assert res.ok and [r.component for r in res.results] == ["rns"] and owner.poll() is None, res.details


def test_with_no_node_running_a_radios_stop_is_the_generic_one(box):
    res = _stop(box, "r1")
    assert {r.component for r in res.results} == {"rns", "sideband", "meshchat", "lxmd", "nomadnet"}, res.details
    assert not [r for r in res.results if "Reticulum node" in r.summary]


def test_a_radio_with_its_own_stand_alone_node_record_keeps_the_generic_stop(box, monkeypatch):
    # reti N1 (a25 v4 N1): a non-member rns record under r1 (an earlier node there) is never a silent "removed"
    _owner_up(box)
    real = Lifecycle.owned_records

    def records(self, comp_id, band=None, role="", rid=None):
        if comp_id == "rns" and rid == "r1":
            return [{"component": "rns", "rid": "r1", "pid": 1}]
        return real(self, comp_id, band=band, role=role, rid=rid)
    monkeypatch.setattr(Lifecycle, "owned_records", records)
    res = _stop(box, "r1", apply=False)
    assert [d for d in res.details if d.startswith("  [stop] ")] == [
        "  [stop] rns", "  [stop] sideband", "  [stop] meshchat", "  [stop] lxmd", "  [stop] nomadnet"], res.details
    assert not [d for d in res.details if "from the Reticulum node" in d], res.details


def test_a_failed_leave_retried_never_touches_the_owners_node(box, monkeypatch):
    # G1 row 242: the leave's teardown succeeds, its other own component (a record under r1) does not verify; the retry
    # (r1 no member any more, the node on r2) leaves as a member: verified, rns alone, none of the owner's processes
    # signalled, its records kept
    from lhpc.core.outcomes import CompResult
    owner = _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    _owners_meshchat_up(box)
    real_recs, real_stop = Lifecycle.owned_records, Lifecycle.stop
    stale = {"on": True}

    def records(self, comp_id, band=None, role="", rid=None):
        if comp_id == "meshchat" and rid == "r1" and stale["on"]:
            return [{"component": "meshchat", "rid": "r1", "pid": 1}]
        return real_recs(self, comp_id, band=band, role=role, rid=rid)

    def lstop(self, comp, *a, **kw):
        if comp.id == "meshchat" and stale["on"]:
            return CompResult(component="meshchat", action="stop", outcome=Outcome.ENDPOINT_STILL_PRESENT,
                              summary="no owned process, but readiness endpoint(s) still present: 127.0.0.1:8790")
        return real_stop(self, comp, *a, **kw)
    monkeypatch.setattr(Lifecycle, "owned_records", records)
    monkeypatch.setattr(Lifecycle, "stop", lstop)
    owners = real_recs(box.svc._lifecycle(), "rns", role=None, rid="r2")
    first = _stop(box, "r1")
    assert not first.ok and [r.component for r in first.results] == ["rns", "meshchat"], first.details
    again = _stop(box, "r1")                       # the record still there: never abandoned, its stop reports again
    assert not again.ok and [r.component for r in again.results] == ["rns", "meshchat"], again.details
    stale["on"] = False
    retry = _stop(box, "r1")                       # Part 4: a radio outside the running node leaves as a member
    assert retry.ok and [r.component for r in retry.results] == ["rns"], retry.details
    assert owner.poll() is None and real_recs(box.svc._lifecycle(), "rns", role=None, rid="r2") == owners


def test_a_members_stop_plan_lists_its_rns_step_alone(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = _stop(box, "r1", apply=False)
    assert res.ok and [d for d in res.details if d.startswith("  [stop] ")] == ["  [stop] rns"], res.details
    assert "1 component(s)" in res.summary


def test_a_component_with_a_record_under_the_member_is_still_in_its_stop(box, monkeypatch):
    # N1: a record under the member's own radio pulls its component in (never a silent leftover)
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    real = Lifecycle.owned_records

    def records(self, comp_id, band=None, role="", rid=None):
        if comp_id == "meshchat" and rid == "r1":
            return [{"component": "meshchat", "rid": "r1", "pid": 1}]
        return real(self, comp_id, band=band, role=role, rid=rid)
    monkeypatch.setattr(Lifecycle, "owned_records", records)
    res = _stop(box, "r1", apply=False)
    assert [d for d in res.details if d.startswith("  [stop] ")] == ["  [stop] rns", "  [stop] meshchat"], res.details


def test_a_component_target_on_a_member_keeps_its_own_stop(box):
    # a25 C1: only a whole-stack target is filtered; `stop meshchat` on a member's radio is the operator's word about it
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    res = _stop(box, "r1", apply=False, target="meshchat")
    assert [d for d in res.details if d.startswith("  [stop] ")] == ["  [stop] meshchat"], (res.summary, res.details)


def test_a_client_stop_that_does_not_verify_says_it_released_nothing(box):
    # plan v2 Part 2: the owner's own stop meets a MeshChat on 8790 it has no record of: not verified, nothing released
    _owner_up(box)
    _owners_meshchat_up(box)
    res = _stop(box, "r2")
    assert not res.ok
    assert "  [kept] daemon band(s) and dependency stacks: not released (this stop did not verify)" in res.details
    assert not [d for d in res.details if d.startswith(("  [stopped daemon]", "  [stopped dependency]"))], res.details


# ---- a daemon stop takes its radio out of the node first (PLAN-DAEMON-STOP-RNS v4) -----------------------------------

def _daemon_member(box, rid="r4"):
    """`rid` (the r4 stick: the daemon backend) joined to the node on r2, as a live member."""
    from lhpc.core import reticulum_members
    reticulum_members._save_intent(box.svc, rid, "r2")
    assert reticulum_members.attach(box.svc, "r2", rid) == ""


def _owner_on_daemon(box):
    """The node's owner r2 reached through its radio's daemon (its saved backend), r4 a live member on its daemon."""
    owner = _owner_up(box)
    radios_fixture.reticulum_backend(box.root, ["r2"], "daemon")
    _daemon_member(box)
    return owner


def _daemon_stop(box, rid, apply=False, band=""):
    from lhpc.core import radio_start
    return box.svc.stop("daemon", apply=apply, band=band, inst=radio_start.daemon_inst(rid, "868") if rid else None)


def _deps(res):
    return [r.component for r in res.results if r.component.startswith("reticulum")]


def test_a_daemon_stop_on_a_members_radio_takes_it_out_of_the_node_first(box):
    # red-before (8d8a90e2): the member's radio named no dependent (the one node's instance = its owner's radio)
    owner = _owner_on_daemon(box)
    plan = _daemon_stop(box, "r4")
    assert plan.data["dependents"] == ["reticulum@r4"], plan.details
    assert "  [stop dependent] reticulum@r4: leaves the Reticulum node (it keeps running on r2)" in plan.details
    res = _daemon_stop(box, "r4", apply=True)
    assert res.ok, res.summary + "\n".join(res.details)
    assert _deps(res) == ["reticulum@r4"] and res.results[-1].component == "loraham-daemon"
    assert ("detach_interface", "LoRa r4") in box.node.calls and owner.poll() is None
    assert (_sections(box), _member(box, "r4"), _intent(box, "r4")) == (["[[LoRa r2]]"], [], "r2")      # R3 intent


def test_a_daemon_stop_on_the_owners_radio_stops_the_node_and_ends_its_memberships(box):
    owner = _owner_on_daemon(box)
    plan = _daemon_stop(box, "r2")
    assert plan.data["dependents"] == ["reticulum@r2"], plan.details
    # red-before (8d8a90e2): the dependent named, what its stop does not
    assert plan.details[-2:] == ["  [stop dependent] reticulum@r2: the Reticulum node stops",
                                 "  [also disconnects] reticulum@r4"], plan.details
    res = _daemon_stop(box, "r2", apply=True)
    assert res.ok, res.summary + "\n".join(res.details)
    assert _deps(res) == ["reticulum@r2"] and owner.wait(timeout=10) is not None
    # R3: a radio's daemon stop is band-scoped (its radio's band): no operator intent passes, r4's intent stays
    assert (_member(box, "r4"), _intent(box, "r4")) == ([], "r2")


def test_a_daemon_stop_on_a_member_of_an_spi_node_names_it(box):
    # red-before (8d8a90e2): the ea9fb906 shape (owner on SPI, the member on its daemon) named nothing
    _owner_up(box)
    _daemon_member(box)
    plan = _daemon_stop(box, "r4")
    assert plan.data["dependents"] == ["reticulum@r4"], plan.details
    assert "  [stop dependent] reticulum@r4: leaves the Reticulum node (it keeps running on r2)" in plan.details


def test_a_member_teardown_that_fails_leaves_the_daemon_up(box):
    _owner_up(box)
    _daemon_member(box)
    box.node.j_down = True
    res = _daemon_stop(box, "r4", apply=True)
    assert not res.ok and "  [blocked] loraham-daemon: a dependent is still running — daemon left up" in res.details
    assert len(_member(box, "r4")) == 1 and _intent(box, "r4") == "r2"
    assert not any("kill" in d for d in res.details), res.details               # the node's process is r2's too


@pytest.mark.parametrize("joined", [True, False])
def test_a_node_stop_that_fails_names_its_process_only_when_no_other_radio_uses_it(box, monkeypatch, joined):
    from lhpc.core.service_base import ActionResult
    owner = _owner_on_daemon(box) if joined else _owner_up(box)
    radios_fixture.reticulum_backend(box.root, ["r2"], "daemon")
    real = ControllerService.stop
    monkeypatch.setattr(ControllerService, "stop", lambda self, target, **k: real(self, target, **k)
                        if target == "daemon" else ActionResult(False, "not verified stopped"))
    res = _daemon_stop(box, "r2", apply=True)
    assert not res.ok and _deps(res) == ["reticulum@r2"]
    assert [d.strip() for d in res.details if "kill " in d] == ([] if joined else [f"kill {owner.pid} to stop rns"])


def test_the_web_stop_of_a_members_daemon_names_the_member_and_what_it_does(box, web, csrf):
    _owner_up(box)
    _daemon_member(box)
    client = web(service_factory=lambda: box.svc)
    page = client.post("/action", data={"_csrf": csrf(client), "op": "stop", "target": "daemon@r4"}).get_data(as_text=True)
    assert re.search(r"Other running stacks depend on this:</strong>\s*reticulum@r4\.", page), page
    assert "[stop dependent] reticulum@r4: leaves the Reticulum node (it keeps running on r2)" in page


def test_a_daemon_stop_where_reticulum_runs_on_spi_or_not_at_all_names_none(box):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0      # r1 on SPI
    assert _daemon_stop(box, "r4").data["dependents"] == []                          # nothing on r4
    _daemon_member(box)                                                             # the node now on a daemon too
    assert _daemon_stop(box, "r1").data["dependents"] == []


def test_a_daemon_restart_keeps_the_node_and_its_members(box, monkeypatch):
    # R5: the restart's stop leg leaves the node as it is (the interface rides through on READY); a25 C2: its preflight
    # passes without stop_owners on the member's and the owner's radio (G1 256 B1: no node holder excluded, dry-run and apply)
    from lhpc.core import radio_start
    from lhpc.core.service_base import ActionResult
    owner = _owner_on_daemon(box)
    real_start = ControllerService.start
    monkeypatch.setattr(ControllerService, "start", lambda self, t, apply=False, *a, **kw: ActionResult(True, "started")
                        if t == "daemon" and apply else real_start(self, t, apply, *a, **kw))
    for rid in ("r4", "r2"):
        inst = radio_start.daemon_inst(rid, "868")
        plan = box.svc.restart("daemon", band="868", inst=inst)
        assert plan.ok and plan.data["dependents"] == [], plan.details
        res = box.svc.restart("daemon", apply=True, band="868", inst=inst)
        assert res.ok, res.summary + "\n".join(res.details)
        assert not _deps(res) and not [c for c in box.node.calls if c[:1] == ("detach_interface",)]
    assert owner.poll() is None and len(_member(box, "r4")) == 1 and _intent(box, "r4") == "r2"
    assert _sections(box) == ["[[LoRa r2]]", "[[LoRa r4]]"]


def test_a_band_daemon_stop_takes_the_members_out_before_the_node_stops(box):
    owner = _owner_on_daemon(box)
    plan = _daemon_stop(box, "", band="868")
    assert plan.data["dependents"] == ["reticulum@r4", "reticulum@r2"], plan.details
    res = _daemon_stop(box, "", apply=True, band="868")
    assert res.ok, res.summary + "\n".join(res.details)
    assert _deps(res) == ["reticulum@r4", "reticulum@r2"] and ("detach_interface", "LoRa r4") in box.node.calls
    assert owner.wait(timeout=10) is not None and _member(box, "r4") == []



def test_a_failed_member_stop_offers_no_kill_and_says_how_it_ends(box, web, csrf):
    # Part K (his H finding; red-before 8d8a90e2): the failed member stop rendered "Yes, kill" over the M8 refusal
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    box.node.j_down = True
    client = web(service_factory=lambda: box.svc)
    r = client.post("/action", data={"_csrf": csrf(client), "op": "stop", "target": "reticulum@r1", "confirmed": "yes"})
    assert r.status_code in (302, 303) and "kill" not in r.headers["Location"]
    page = client.get(r.headers["Location"], headers={"Host": "localhost:8443"}).get_data(as_text=True)
    assert "Cannot kill reticulum@r1: it is a member of the node on r2" in page and 'id="kill-form"' not in page


def test_a_band_daemon_stop_whose_member_does_not_leave_never_stops_the_node(box):
    # R7 fail closed (red-before 8d8a90e2 + R1: the owner's node stopped after r4's failed detach, r4's record left
    # against a node that is gone)
    from lhpc.core.outcomes import Outcome
    owner = _owner_on_daemon(box)
    box.node.j_down = True
    res = _daemon_stop(box, "", apply=True, band="868")
    assert not res.ok and owner.poll() is None and len(_member(box, "r4")) == 1
    assert [(r.component, r.outcome) for r in res.results if r.component.startswith("reticulum")] == [
        ("reticulum@r4", Outcome.UNVERIFIED), ("reticulum@r2", Outcome.BLOCKED)]
    assert "  [not attempted] dependent reticulum@r2: reticulum@r4 did not stop first" in res.details
    assert "  [blocked] loraham-daemon: a dependent is still running — daemon left up" in res.details


def _band_release_spy(monkeypatch):
    """Only the daemon's own band stop recorded, not run: [(band, rid)]; the daemon reachable. The dependents check is
    the real one (an owner's Stop: the member's records already gone when its daemon is asked)."""
    import types

    from lhpc.core.service_base import ActionResult
    released, real_stop = [], ControllerService.stop

    def stop(self, target, apply=False, *a, **kw):
        if kw.get("band"):
            released.append((kw["band"], getattr(kw.get("inst"), "rid", "")))
            return ActionResult(True, "stopped")
        return real_stop(self, target, apply, *a, **kw)
    monkeypatch.setattr(ControllerService, "stop", stop)
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": types.SimpleNamespace(reachable=True))
    return released


def test_the_owners_stop_plan_names_the_member_daemon_it_releases(box, monkeypatch):
    # red-before (3cbd363b): the plan named the disconnect, not the member's daemon its apply leaves or takes down
    _owner_up(box)
    _daemon_member(box)
    released = _band_release_spy(monkeypatch)
    plan = _stop(box, "r2", apply=False)
    assert "  [also stops] daemon@r4 868 MHz: no other stack needs it" in plan.details, plan.details
    assert released == [] and len(_member(box, "r4")) == 1


def test_the_owners_stop_releases_the_daemon_its_member_brought_up(box, monkeypatch):
    # red-before (3cbd363b, kit row 13): the owner's Stop ended the membership and left the member's daemon running
    owner = _owner_up(box)
    _daemon_member(box)
    released = _band_release_spy(monkeypatch)
    res = _stop(box, "r2")
    assert res.ok, res.summary + "\n".join(res.details)
    assert owner.wait(timeout=10) is not None and released == [("868", "r4")]
    assert "  [stopped daemon] daemon@r4 868: no other stack needs it" in res.details, res.details
    assert (_member(box, "r4"), _intent(box, "r4")) == ([], "")


@pytest.mark.parametrize("on, want", [("r4", []), ("r1", [("868", "r4")])])
def test_the_owners_stop_keeps_a_member_daemon_only_while_a_stack_on_that_radio_uses_it(box, monkeypatch, on, want):
    # the member's radio decides: a stack on another radio's daemon never keeps the member's
    import types
    _owner_up(box)
    _daemon_member(box)
    real_insts = instances.running_insts
    released = _release_spy(monkeypatch, "kiss")
    monkeypatch.setattr(instances, "running_insts", lambda svc, d: [types.SimpleNamespace(rid=on)] if d == "kiss"
                        else real_insts(svc, d))
    plan = _stop(box, "r2", apply=False)
    assert bool([d for d in plan.details if "daemon@r4" in d]) == bool(want), plan.details
    res = _stop(box, "r2")
    assert res.ok and released == want, (res.details, released)


@pytest.mark.parametrize("how", radios_fixture.OUT_OF_LIST, ids=lambda h: h or "listed")
@pytest.mark.parametrize("on", ["r2", "r1"], ids=["node stop", "disconnect"])
def test_a_stop_ends_the_daemon_of_its_member_and_nothing_on_another_radio(box, monkeypatch, on, how):
    # r1 joined on its daemon; kiss@r4 runs on r4's daemon, 868 too. The hardware list may no longer have r1 there.
    radios_fixture.reticulum_backend(box.root, ["r1"], "daemon")
    _owner_up(box)
    _daemon_member(box, "r1")
    procs = radios_fixture.live(box.svc, monkeypatch, box.spawned, "daemon@r1", "daemon@r4", "kiss@r4")
    radios_fixture.out_of_list(box.root, (*SPI868, PINE), "r1", how)
    named = "daemon@r1 868" if on == "r2" else "daemon 868"
    plan = _stop(box, on, apply=False)
    assert plan.ok and f"[also stops] {named} MHz" in "\n".join(plan.details), plan.details
    res = _stop(box, on)
    assert res.ok and f"[stopped daemon] {named}:" in "\n".join(res.details), res.details
    assert [n for n, p in procs.items() if p.poll() is None] == ["daemon@r4", "kiss@r4"]
    assert (_member(box, "r1"), _intent(box, "r1")) == ([], "")


@pytest.mark.parametrize("how", radios_fixture.OUT_OF_LIST, ids=lambda h: h or "listed")
def test_the_nodes_stop_ends_its_own_saved_memberships_and_no_other_nodes(box, how):
    # r1's Connect is saved, but r1 is no member of the running node: its stick was out at the node's start, say.
    # r4's Connect is saved for a node on r1.
    _owner_up(box)
    _rm._save_intent(box.svc, "r1", "r2")
    _rm._save_intent(box.svc, "r4", "r1")
    radios_fixture.out_of_list(box.root, (*SPI868, PINE), "r1", how)
    assert (_intent(box, "r1"), _intent(box, "r4")) == ("r2", "r1")
    assert _stop(box, "r2").ok and (_intent(box, "r1"), _intent(box, "r4")) == ("", "r1")


def test_the_owners_stop_releases_nothing_for_an_spi_member(box, monkeypatch):
    # a member on its own radio's driver (no daemon) has no daemon to release
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    released = _band_release_spy(monkeypatch)
    plan = _stop(box, "r2", apply=False)
    assert not [d for d in plan.details if "daemon@" in d], plan.details
    res = _stop(box, "r2")
    assert res.ok and released == [] and _member(box, "r1") == [], (res.details, released)


def test_an_owner_restart_keeps_its_members_daemons(box, monkeypatch):
    _owner_up(box)
    _daemon_member(box)
    released = _band_release_spy(monkeypatch)
    res = box.svc.restart("reticulum", apply=True, inst=instances.copy_of(box.svc, "reticulum", "r2")[0])
    assert res.ok, res.summary + "\n".join(res.details)
    assert released == [] and _intent(box, "r4") == "r2"


# ---- the node's port taken but refusing connections: no second Reticulum -------------------------------------------
def _joined_then_port(box, state):
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    box.node.port, calls = state, len(box.node.calls)
    return calls


def test_a_node_port_that_refuses_connections_starts_nothing_and_reads_as_no_answer(box, web):
    calls = _joined_then_port(box, "held")
    _c, html = _home(box, web)
    # red-before (ead33c7d): "Not connected — not attached — see the Reticulum log" (a private instance answered)
    assert "Not connected — the node does not answer" in html and "not attached" not in html
    assert _running_on(html, "r2") == "Running on r2 Reticulum (RNS)"            # anchor: the owner's card is there
    why = _rm.attach(box.svc, "r2", "r1")
    # red-before (ead33c7d): "the node attached LoRa r1 but does not list it", block + record removed
    assert why and _sections(box) == ["[[LoRa r2]]", "[[LoRa r1]]"] and _member(box, "r1"), why
    assert box.node.own == [] and ("interface_stats",) in box.node.calls[calls:]   # asked the node, started nothing


def test_node_rpc_runs_the_packaged_script_isolated_under_the_nodes_venv_python(box, monkeypatch):
    _owner_up(box)
    seen, run = [], box.node.run
    monkeypatch.setattr(box.svc._system.runner, "run",
                        lambda argv, timeout, cwd=None, env=None: (seen.append(argv), run(argv, timeout, cwd))[1])
    _rm.node_rpc(box.svc, "attach_interface", "LoRa r1")
    src = box.svc._lifecycle().source_dir(_rm._comp(box.svc))
    assert seen == [[str(src / ".venv" / "bin" / "python"), "-I", _SCRIPT,
                     str(box.root / "state" / "reticulum"), "attach_interface", "LoRa r1"]]


def test_node_rpc_forwards_its_callers_timeout_to_the_runner(box, monkeypatch):
    _owner_up(box)
    seen, run = [], box.node.run
    monkeypatch.setattr(box.svc._system.runner, "run",
                        lambda argv, timeout, cwd=None, env=None: (seen.append(timeout), run(argv, timeout, cwd))[1])
    _rm.listed(box.svc, timeout=_rm.VIEW_TIMEOUT_S)                 # a page's one list: a hung RPC never holds a render
    _rm.node_rpc(box.svc, "attach_interface", "LoRa r1")
    assert seen == [_rm.VIEW_TIMEOUT_S, _rm.TIMEOUT_S]


def test_a_free_node_port_reads_as_no_answer_and_an_attach_keeps_block_and_record(box, web):
    _joined_then_port(box, "free")                    # not a red-before: the free state was right at the base too
    _c, html = _home(box, web)
    assert "Not connected — the node does not answer" in html
    assert _rm.attach(box.svc, "r2", "r1") and _sections(box) == ["[[LoRa r2]]", "[[LoRa r1]]"] and _member(box, "r1")
    assert box.node.own == []


@pytest.mark.parametrize("names, rids", [(["LoRaSPIInterface[LoRa r1]"], {"r1"}),
                                         (["LoRaSPIInterface[LoRa r10]"], {"r10"}),
                                         (["LoRa r1"], set()), (["AutoInterface[Default Interface]"], set())])
def test_listed_matches_the_whole_interface_name(box, names, rids):
    box.node._rpc = lambda call, name="": CommandResult(0, json.dumps({"interfaces": [{"name": n, "status": True}
                                                                                      for n in names]}), "")
    assert _rm.listed(box.svc) == rids


@pytest.mark.parametrize("on, held", [("r4", ["868", "r4"]), ("r2", ["868", "r1", "r2", "r4"])], ids=["disconnect", "node stop"])
def test_a_stop_that_releases_a_daemon_takes_no_other_radios_key_late(box, monkeypatch, on, held):
    # A key taken late, under the node lock, can wait for a save of that radio's settings, which waits for the node lock.
    _owner_up(box)
    assert cli.main(["stack", "start", "reticulum@r1", "--join", "--yes"]) == 0
    _daemon_member(box)
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": types.SimpleNamespace(reachable=True))
    taken, real = [], ControllerService._acquire_key

    def acquire(self, stack, k, op, target):
        taken.append((target, k)) if ".radio." in k else None
        return real(self, stack, k, op, target)
    monkeypatch.setattr(ControllerService, "_acquire_key", acquire)
    res = _stop(box, on)
    assert res.ok and any("[stopped daemon]" in d for d in res.details), res.details                 # it did release one
    assert taken == [("reticulum", f"claim.loraham.radio.{k}") for k in held], taken


@pytest.mark.parametrize("gives_up", ["save", "stop"])
def test_a_radio_connected_while_the_nodes_stop_reads_its_members_is_disconnected_with_the_rest(box, monkeypatch, gives_up):
    # Guard: the stop makes its list of locks, then a Connect of r4 runs to its end, then the stop takes its locks. With them
    # held a save of r4's settings takes r4's key and waits for the node lock. The stop ends the node and r4's membership,
    # then waits for r4's key to release its daemon. The save gives up: the stop goes on. The stop gives up: it says so, and
    # r4's daemon stays up.
    _owner_up(box)
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": types.SimpleNamespace(reachable=True))
    saver, r4 = copy.copy(box.svc), instances.copy_of(box.svc, "reticulum", "r4")[0]
    (saver if gives_up == "save" else box.svc)._SELF_LOCK_WAIT_S = 0.2  # the other one waits its 5 s
    keys, members, acquire = ControllerService._lifecycle_lock_keys, _rm.owner_members, ControllerService._acquire_key
    joined, saved, waits, asked = [], [], threading.Event(), threading.Event()

    def listed(self, op, target, *a, **k):
        out = keys(self, op, target, *a, **k)
        if target == "reticulum" and not joined:
            joined.append(out)
            _daemon_member(box)
        return out

    def read(svc, rid):
        out = members(svc, rid)
        if joined and not saved:
            saved.append(other.submit(_rm.after_save, saver, "reticulum", r4))
            assert waits.wait(10)
        return out

    def take(self, stack, k, op, target):
        if (op, k) == ("reload", _rm.NODE_LOCK):                        # the save has r4's key by now
            waits.set()
            assert asked.wait(10)
        elif (op, k) == ("stop", "claim.loraham.radio.r4"):
            asked.set()
        return acquire(self, stack, k, op, target)
    monkeypatch.setattr(ControllerService, "_lifecycle_lock_keys", listed)
    monkeypatch.setattr(ControllerService, "_acquire_key", take)
    monkeypatch.setattr(_rm, "owner_members", read)
    with ThreadPoolExecutor(1) as other:
        res = _stop(box, "r2")
    assert [k for k in joined[0] if ".radio." in k] == ["claim.loraham.radio.868", "claim.loraham.radio.r2"], joined   # not r4's
    stopped = gives_up == "save"
    assert ("saved, not reloaded" in saved[0].result()[0]) == stopped, saved[0].result()
    told = f"[{'stopped' if stopped else 'unverified'} daemon] daemon@r4 868:"
    assert res.ok == stopped and [d for d in res.details if told in d], (res.summary, res.details)
    assert (_member(box, "r4"), _intent(box, "r4")) == ([], "")
