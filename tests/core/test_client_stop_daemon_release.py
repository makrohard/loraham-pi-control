"""K8f S4-4a2 (K8F-S4-DESIGN-v4, G1-K8F-S4-D3 B5): a client's stop releases ITS radio's daemon (daemon@rN) when no
other running client is on that radio, never the band's daemon(s): two radios on 433 (r1, r2), kiss on both; the stop
of kiss@r1 releases daemon@r1 only, kiss@r2 keeps daemon@r2."""
import dataclasses
import subprocess

import pytest
import radios_fixture

from lhpc.adapters.cli import main as cli
from lhpc.core import instances
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem, Listener
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def test_a_client_stop_releases_its_own_radios_daemon_only(tmp_path, monkeypatch):
    # red on 91338805: the band's release stop(daemon, band="433") without an instance (both radios' daemons)
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))           # r1 + r2, both 433
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    k1, k2 = (instances.parse_target(svc, f"kiss@{r}", "start")[1] for r in ("r1", "r2"))
    monkeypatch.setattr(type(svc), "stop_dependents", lambda self, target, bands=None: ["kiss"])
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: [k2] if sid == "kiss" else None)
    real_view = type(svc).daemon_view
    monkeypatch.setattr(type(svc), "daemon_view",
                        lambda self, band, rid="": dataclasses.replace(real_view(self, band, rid), reachable=True))
    real_stop, released = type(svc).stop, []

    def spy(self, target, *a, **k):
        if target == "daemon":
            released.append((k.get("band"), getattr(k.get("inst"), "rid", None)))
            return ActionResult(True, "released")
        return real_stop(self, target, *a, **k)
    monkeypatch.setattr(type(svc), "stop", spy)
    svc.stop("kiss", apply=True, inst=k1)
    assert released == [("433", "r1")], released


@pytest.mark.parametrize("other_rid, released", [("r2", [("433", "r1")]), ("r1", [])])
def test_another_stacks_client_keeps_only_its_own_radios_daemon(tmp_path, monkeypatch, other_rid, released):
    # graywolf runs on the same band: on r2 it does not need daemon@r1 (released); on r1 it does (kept).
    # red on 91338805 for r2: the band rule kept every daemon of the band while any client ran on it
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    k1 = instances.parse_target(svc, "kiss@r1", "start")[1]
    g = instances.parse_target(svc, f"graywolf@{other_rid}", "start")[1]
    monkeypatch.setattr(type(svc), "stop_dependents", lambda self, target, bands=None: ["kiss", "graywolf"])
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: [g] if sid == "graywolf" else [])
    real_view = type(svc).daemon_view
    monkeypatch.setattr(type(svc), "daemon_view",
                        lambda self, band, rid="": dataclasses.replace(real_view(self, band, rid), reachable=True))
    real_stop, got = type(svc).stop, []

    def spy(self, target, *a, **k):
        if target == "daemon":
            got.append((k.get("band"), getattr(k.get("inst"), "rid", None)))
            return ActionResult(True, "released")
        return real_stop(self, target, *a, **k)
    monkeypatch.setattr(type(svc), "stop", spy)
    svc.stop("kiss", apply=True, inst=k1)
    assert got == released, got


def test_the_stop_preview_announces_the_same_release_as_the_apply(tmp_path, monkeypatch):
    # G1-K8F-S4-4A N1: the plan of kiss@r1's stop (graywolf on r2) says it also stops the daemon (daemon@r1), as the
    # apply does; red on 09b07002: the preview's own band rule saw graywolf on the band and announced nothing
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    k1, g2 = (instances.parse_target(svc, k, "start")[1] for k in ("kiss@r1", "graywolf@r2"))
    monkeypatch.setattr(type(svc), "stop_dependents", lambda self, target, bands=None: ["kiss", "graywolf"])
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: [g2] if sid == "graywolf" else [])
    monkeypatch.setattr(type(svc), "stack_running", lambda self, sid: sid in ("kiss", "graywolf"))
    real_view = type(svc).daemon_view
    monkeypatch.setattr(type(svc), "daemon_view",
                        lambda self, band, rid="": dataclasses.replace(real_view(self, band, rid), reachable=True))
    plan = svc.stop("kiss", apply=False, inst=k1)
    assert "  [also stops] daemon 433 MHz: no other stack needs it" in plan.details, plan.details


def _ready(rid):
    return f"STATUS ID={rid} BOUND=- RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n".encode()


class _Box:
    """r1 + r2, both 433, whose launches are real processes: each one's command line is what /proc shows while it lives.
    A launched daemon answers READY on its CONF socket; `lose_sockets` leaves the processes alone (an update that moved
    the sockets, or a daemon that hangs)."""

    def __init__(self, root, monkeypatch):
        radios_fixture.write(root, (radios_fixture.R1, radios_fixture.R2))
        self.procs, self.fake = {}, FakeSystem()
        monkeypatch.setattr(self.fake, "cmdlines", lambda: {
            p.pid: argv for p, argv in self.procs.values() if p.poll() is None})
        monkeypatch.setattr(self.fake, "tcp_listeners", lambda: [
            Listener("ipv4", "127.0.0.1", port, pid) for pid, argv in self.fake.cmdlines().items()
            for tool, port in (("loraham-kiss-tnc", 8001), ("graywolf", 8080)) if argv[0].endswith(f"/{tool}")])
        monkeypatch.setattr(self.fake, "owner_pid", lambda inode, budget_s: (inode, False))      # inode = its pid
        monkeypatch.setattr(self.fake, "run", lambda argv, timeout, cwd=None, env=None: CommandResult(0, "", ""))
        self.svc = ControllerService(system=self.fake.system, paths=Paths(runtime_root=root))

        def spawn(argv, log, cwd=None, env=None):
            open(str(log), "a").close()
            return self.run(argv).pid
        for name in ("is_built", "_source_present", "_build_complete"):
            monkeypatch.setattr(ControllerService, name, lambda self, c: True)
        monkeypatch.setattr(ControllerService, "install_blocker", lambda self, c: "")
        monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp: [])
        monkeypatch.setattr(Lifecycle, "OBSERVE_TIMEOUT_S", 0.0)
        monkeypatch.setattr(ControllerService, "_lifecycle", lambda self: Lifecycle(
            self._paths, self.stacks(), self.config(), self._system, spawn=spawn))
        monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: self.svc)

    def run(self, argv):
        p = subprocess.Popen(["sleep", "120"], start_new_session=True,      # wallclock: a live launch, ended after the test
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs[p.pid] = (p, list(argv))
        if "--id" in argv:
            rid = argv[argv.index("--id") + 1]
            self.fake.unix_replies[f"/fake/state/loraham/loraconf-{rid}.sock"] = _ready(rid)
        return p

    def start(self, key):
        sid, inst, band, why = instances.resolve(self.svc, key)
        assert why == "", why
        res = self.svc.start(sid, apply=True, band=band, inst=inst)
        assert res.ok, res.summary + "\n".join(res.details)

    def lose_sockets(self):
        self.fake.unix_replies.clear()

    def daemons(self, rid):
        """The live daemons of `rid`, by pid."""
        return {p.pid for p, argv in self.procs.values()
                if p.poll() is None and "--id" in argv and argv[argv.index("--id") + 1] == rid}


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = _Box(tmp_path, monkeypatch)
    yield b
    for p, _argv in b.procs.values():
        p.kill()
        p.wait()


def test_a_restart_renews_a_live_daemon_whose_socket_is_gone(box):
    # red before: the stop skipped a daemon that did not answer, so the start refused ("still holds the radio")
    box.start("kiss@r1")
    (old,) = box.daemons("r1")
    box.lose_sockets()
    assert cli.main(["stack", "restart", "kiss@r1", "--yes"]) == 0
    (new,) = box.daemons("r1")
    assert new != old


def test_a_stop_never_ends_a_daemon_this_root_did_not_start(box):
    # another LHPC root's daemon of the same radio id, its socket not readable here: never signalled, never called released
    box.start("kiss@r1")
    (own,) = box.daemons("r1")
    p, argv = box.procs[own]
    other = box.run(argv)
    p.kill()
    p.wait()
    (record,) = box.svc._paths.under("state", "owned").glob(f"loraham-daemon__*__{own}__*.json")
    record.unlink()
    box.lose_sockets()
    res = box.svc.stop("kiss", apply=True, band="433", inst=instances.copy_of(box.svc, "kiss", "r1")[0])
    assert box.daemons("r1") == {other.pid}
    assert not res.ok and "daemon 433 release NOT verified" in "\n".join(r.summary for r in res.results)


@pytest.mark.parametrize("missing", [("--id",), ("--id", "--radio")])
def test_a_restart_never_ends_a_process_it_cannot_identify(box, missing):
    # a daemon without `--id` may be another radio's, with or without its band: the stop leaves it, the start refuses
    box.start("kiss@r1")
    (p, argv), = [box.procs[pid] for pid in box.daemons("r1")]
    for option in missing:
        i = argv.index(option)
        del argv[i:i + 2]
    box.lose_sockets()
    assert cli.main(["stack", "restart", "kiss@r1", "--yes"]) != 0
    assert p.poll() is None


def test_a_stop_leaves_another_radios_daemon(box):
    # only r2's daemon lives, its socket gone too: the stop of kiss@r1 is not its business
    box.start("kiss@r1")
    for pid in box.daemons("r1"):
        box.procs[pid][0].kill()
        box.procs[pid][0].wait()
    box.start("daemon@r2")
    box.lose_sockets()
    res = box.svc.stop("kiss", apply=True, band="433", inst=instances.copy_of(box.svc, "kiss", "r1")[0])
    assert res.ok, res.summary + "\n".join(res.details)
    assert box.daemons("r2") and not [r for r in res.results if r.component == "loraham-daemon"]      # no release claimed


@pytest.mark.parametrize("stack, renewed", [("graywolf", True), ("kiss", False)])
def test_a_daemon_another_running_program_needs_is_kept(box, stack, renewed):
    # Graywolf runs on kiss on the daemon. Restarting Graywolf brings the whole chain down and up; restarting only kiss
    # leaves the daemon Graywolf still needs, so the start refuses
    assert box.svc.set_operator_identity(callsign="XX0XXA").ok
    box.start("graywolf@r1")
    (old,) = box.daemons("r1")
    box.lose_sockets()
    assert (cli.main(["stack", "restart", f"{stack}@r1", "--yes"]) == 0) is renewed
    (now,) = box.daemons("r1")
    assert (now != old) is renewed


def test_a_daemon_restart_ends_a_daemon_whose_socket_is_gone(box):
    # the command the start's refusal names
    box.start("daemon@r1")
    (old,) = box.daemons("r1")
    box.lose_sockets()
    assert cli.main(["stack", "restart", "daemon@r1", "--yes"]) == 0
    (new,) = box.daemons("r1")
    assert new != old
