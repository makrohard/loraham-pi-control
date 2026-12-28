"""Tests for dependency run-order and the daemon auto-start/reconfigure logic."""

from __future__ import annotations

import marker_fixture

import pytest
import launch_band_fixture
import radios_fixture

from lhpc.core.paths import Paths
from lhpc.core import commands, instances
from lhpc.core import config as cfgmod
from lhpc.core import jobs as jobs_mod
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.services import ActionResult, ControllerService
from seams import seed_installed


_STAND_IN = ("src", "loraham-daemon", "loraham_daemon", "loraham_daemon")     # the tests' `#!/bin/sh` daemon


@pytest.fixture(autouse=True)
def _stand_ins(tmp_path, monkeypatch):
    """The stand-in daemons THIS test spawns: the Popen objects of the product's own launch (lifecycle Popen,
    start_new_session) whose program (cwd + argv[0]) is this test's stand-in, recorded through the Popen entry the
    suite already guards; the teardown waits for each (_reap). W3-LAB-FLAKES-DIAG a8c40e57: the product launches
    detached and never waits, so the stand-in stayed <defunct> under the xdist worker and read as a foreign daemon to
    a concurrent lab."""
    import subprocess
    path, spawned, current = str(tmp_path.joinpath(*_STAND_IN)), [], subprocess.Popen   # conftest's shell guard

    def recording(args, *a, **k):
        import os
        proc = current(args, *a, **k)
        if isinstance(args, (list, tuple)) and args and os.path.join(str(k.get("cwd") or ""), str(args[0])) == path:
            spawned.append(proc)                         # the launch runs `loraham_daemon/loraham_daemon` in its source
        return proc
    monkeypatch.setattr(subprocess, "Popen", recording)
    yield spawned
    _reap(spawned)


def _reap(spawned) -> None:
    """Wait for each stand-in this test launched, bounded: it ends by itself (a sub-second script), so no signal is sent at
    all (none can reach a reused pid or a foreign group); one that does not exit within 5 s fails the test
    (subprocess.TimeoutExpired), it is never left behind silently."""
    for proc in spawned:
        proc.wait(timeout=5)


@pytest.mark.needs_session
def test_the_reaper_waits_for_each_stand_in_and_leaves_no_zombie(tmp_path, _stand_ins):
    # G1-ZR N5: its own target, launched as the product launches one (relative argv in its source dir, setsid)
    import os
    import subprocess
    binp = tmp_path.joinpath(*_STAND_IN)
    binp.parent.mkdir(parents=True)
    binp.write_text("#!/bin/sh\nsleep 0.1\n")             # wallclock: the stand-in's own 0.1 s end is what is waited for
    os.chmod(binp, 0o755)
    proc = subprocess.Popen(["loraham_daemon/loraham_daemon"], cwd=str(binp.parent.parent), start_new_session=True)
    assert _stand_ins == [proc]
    _reap(_stand_ins)
    assert proc.returncode == 0                                           # it ended by itself and was waited for


@pytest.mark.needs_session
def test_a_daemon_start_here_leaves_no_stand_in_after_the_reaper(tmp_path, _stand_ins):
    # red-before on cc8dabbf: a <defunct> loraham_daemon child stayed after test_run_order.py (measured: one Z)
    svc = _daemon_svc(tmp_path, {})
    svc.start("daemon", apply=True)
    assert _stand_ins, "the start spawned no stand-in through the product's launch: this test proves nothing"
    _reap(_stand_ins)
    assert all(p.returncode is not None for p in _stand_ins)              # each one waited for: no <defunct>


# The kiss TNC is endpoint-ready: a healthy kiss needs its 127.0.0.1:8001 listener present.
_KISS_LISTENER = Listener(family="ipv4", ip="127.0.0.1", port=8001, inode=1)



def _svc(tmp_path, *installed):
    return ControllerService(system=FakeSystem(paths=seed_installed(tmp_path, *installed)).system,
                             paths=Paths(runtime_root=tmp_path))


def test_run_order_puts_daemon_before_app(tmp_path):
    order = _svc(tmp_path)._run_order("kiss")
    ids = [c.id for _, c in order]
    assert ids == ["loraham-daemon", "loraham-kiss-tnc"]


def test_daemon_needs_band_and_tx_from_app(tmp_path):
    svc = _svc(tmp_path)
    radio, tx = svc._daemon_needs(svc._run_order("kiss"), None)
    assert radio == "433" and tx == "MANAGED"
    radio, tx = svc._daemon_needs(svc._run_order("meshcom-bridge"), None)
    assert radio == "433" and tx == "MANAGED"         # bridge requires MANAGED
    # CADIDLE is no longer forced via requires_daemon_cadidle — it is a configurable per-stack
    # daemon param (default 28 for meshcom) applied at start:
    assert svc._daemon_param_applies("meshcom", "r1").get("CADIDLE") == "28"


def test_daemon_stack_uses_the_requested_band(tmp_path):
    svc = _svc(tmp_path)
    order = svc._run_order("daemon")
    assert [c.id for _, c in order] == ["loraham-daemon"]
    radio, tx = svc._daemon_needs(order, "868")
    assert radio == "868"                              # the operation band is the daemon's radio


def test_optional_component_soft_unless_autostart(tmp_path):
    from lhpc.core.config import save_stack_config
    svc = _svc(tmp_path)
    ser = "loraham-kiss-serial"
    assert ser not in [c.id for _, c in svc._run_order("kiss")]      # soft by default
    save_stack_config(svc._paths, "kiss", {f"autostart_{ser}": "on"})
    assert ser in [c.id for _, c in svc._run_order("kiss")]          # opted in
    # A test FIXTURE is not an autostart choice (this used to assert the opposite, on the
    # fixture relay): a stale tick silently replayed a synthetic position on every start once
    # the checkboxes were removed. Naming it directly stays the one way to run it.
    gps = "meshcom-gps-relay"
    save_stack_config(svc._paths, "meshcom", {f"autostart_{gps}": "on"})
    assert gps not in [c.id for _, c in svc._run_order("meshcom")]
    assert [c.id for _, c in svc._run_order(gps)] == [gps]           # explicit run allowed


def test_radio_overview_maps_stacks_to_bands(tmp_path):
    radios = _svc(tmp_path, "kiss", "meshcom", "meshtastic", "meshcore", "chat", "voice").radio_overview()
    by_band = {r["band"]: r for r in radios}
    assert set(by_band) == {"433", "868"}
    s433 = {s["id"] for s in by_band["433"]["startable"]}
    s868 = {s["id"] for s in by_band["868"]["startable"]}
    assert {"kiss", "meshcom"} <= s433
    assert {"meshtastic", "meshcore"} <= s868
    assert "daemon" not in s433 and "daemon" not in s868   # daemon is the radio itself
    # interactive stacks (chat/voice) sit in the dropdown until "run", then become
    # a dismissable command block — none are active here, so no interactive blocks.
    assert {"chat", "voice"} <= s433
    assert by_band["433"]["interactive"] == [] and by_band["868"]["interactive"] == []



def test_a_stack_running_on_one_band_is_not_offered_on_the_other(tmp_path, monkeypatch):
    """A multi-band stack runs on one band at a time, and a start on its other band is refused
    while it is up — so that other column must not offer it in its start dropdown. Stopped, it
    is offered on every band it may use."""
    from lhpc.core.model import RunState
    svc = _svc(tmp_path, "graywolf")
    stopped = {r["band"]: r for r in svc.radio_overview()}
    assert all("graywolf" in {s["id"] for s in stopped[b]["startable"]} for b in ("433", "868"))
    snap = svc.build_snapshot()
    snap.stack("graywolf").components["graywolf"].run_state = RunState.RUNNING
    monkeypatch.setattr(svc, "build_snapshot", lambda *a, **k: snap)
    launch_band_fixture.set_launch_band(svc, "graywolf", "868")
    cards = {r["band"]: r for r in svc.radio_overview()}
    assert "graywolf" in {s["id"] for s in cards["868"]["running"]}
    assert "graywolf" not in {s["id"] for s in cards["433"]["running"]}
    assert "graywolf" not in {s["id"] for s in cards["433"]["startable"]}

def test_interactive_run_shows_block_then_dismiss(tmp_path):
    # Chat's box shows only while its daemon band is USABLE (see the daemon-down test below), so fake a
    # READY daemon on 433 for the marked interactive app to show its command block.
    reply = b"STATUS RADIO=READY TXMODE=MANAGED CADWAIT=1500 CADIDLE=250\n"
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply}, paths=seed_installed(tmp_path, "chat"))
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    marker_fixture.mark(svc, "chat", "433")                  # chat is 433-only
    ro = {r["band"]: r for r in svc.radio_overview()}
    block = [s["id"] for s in ro["433"]["interactive"]]
    assert "chat" in block                               # block in its band column
    assert "chat" not in {s["id"] for s in ro["433"]["startable"]}   # no longer in dropdown
    svc.dismiss_interactive("chat")
    ro = {r["band"]: r for r in svc.radio_overview()}
    assert "chat" in {s["id"] for s in ro["433"]["startable"]}       # back in dropdown


def test_interactive_box_closes_when_daemon_not_usable(tmp_path):
    # BUG FIX: chat "started" (marker set) but not actually running; with NO usable daemon on its band
    # the dashboard box must CLOSE — chat returns to the startable dropdown, not the interactive column.
    # (Reproduces "start chat, then stop the daemon" — the daemon is no longer usable on 433.)
    svc = _svc(tmp_path, "chat")                          # no daemon reachable/usable
    marker_fixture.mark(svc, "chat", "433")
    ro = {r["band"]: r for r in svc.radio_overview()}
    assert ro["433"]["interactive"] == []                                # box closed
    assert "chat" in {s["id"] for s in ro["433"]["startable"]}           # back in the dropdown


def test_client_interfaces_marked_and_transport_excluded(tmp_path):
    svc = _svc(tmp_path)
    # user-facing interfaces are flagged client=true
    kiss_tcp = [e for e in svc.stack("kiss").component("loraham-kiss-tnc").endpoints
                if e.address.endswith(":8001")][0]
    assert kiss_tcp.client and kiss_tcp.scheme == "kiss"
    web = [e for e in svc.stack("meshcom").component("meshcom-qemu").endpoints
           if e.address.endswith(":18083")][0]
    assert web.client and web.scheme == "http"
    # the daemon's CONF/data sockets are transport — never client-facing
    for e in svc.stack("daemon").component("loraham-daemon").endpoints:
        assert not e.client


def test_log_running_false_when_idle(tmp_path):
    svc = _svc(tmp_path)
    assert svc.log_running("daemon") is False           # nothing running
    assert svc.log_running("daemon", job="nope.log") is False


def test_run_blockers_empty_when_idle(tmp_path):
    # Nothing running -> no ownership conflicts.
    assert _svc(tmp_path).run_blockers("meshcore") == []


def test_stop_daemon_cascades_to_dependents(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    fake = FakeSystem(cmdlines_data={4242: ["loraham-kiss-tnc", "--config", "X"]})
    (tmp_path / "x").mkdir()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    assert "kiss" in svc.stop_dependents("daemon")           # kiss depends on daemon
    assert "kiss" in svc.stop("daemon", apply=False).data["dependents"]  # plan surfaces it


def test_blockers_only_real_band_conflicts(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    reply = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"

    def make(sub, cmdlines=None, socks=None):
        p = tmp_path / sub
        p.mkdir()
        fake = FakeSystem(cmdlines_data=cmdlines or {}, unix_replies=socks or {})
        return ControllerService(system=fake.system, paths=Paths(runtime_root=p))

    # daemon serving 433 must NOT block meshcom (a 433 daemon-backed stack uses it)
    s = make("a", {100: ["loraham_daemon"]}, {"/fake/state/loraham/loraconf-r1.sock": reply})
    assert s.run_blockers("meshcom") == []

    # meshtastic running on 868 must NOT block a 433 stack, but MUST block 868 ones
    s = make("b", {200: ["meshtasticd"]})
    launch_band_fixture.set_launch_band(s, "meshtastic", "868")
    assert s.run_blockers("meshcom") == []                       # 433 unaffected
    assert any("r2" in b["resource"] for b in s.run_blockers("meshcore"))  # real 868 conflict


def test_same_frequency_blocks_second_stack(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    # kiss (433) is running; starting another 433 stack must be blocked by it.
    fake = FakeSystem(cmdlines_data={4242: ["loraham-kiss-tnc", "--config", "X"]})
    (tmp_path / "x").mkdir()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "kiss", "433")             # kiss is band-switchable: pin it to 433
    bl = svc.run_blockers("meshcom")
    assert any(b["holder_stack"] == "kiss" and "433" in b["resource"] for b in bl)
    # An 868 stack is unaffected by a 433 occupant.
    assert svc.run_blockers("meshcore") == []


@pytest.mark.needs_session
def test_active_jobs_tracks_live_and_prunes_dead(tmp_path):
    import os
    svc = _svc(tmp_path)
    jobs_mod.write_job_marker(svc._paths, "test-a.log", os.getpid(), "loraham-daemon", "test")  # alive
    jobs_mod.write_job_marker(svc._paths, "test-b.log", 2147480000, "loraham-daemon", "build")  # dead pid
    jobs = svc.active_jobs()
    names = {j["log"] for j in jobs}
    assert "test-a.log" in names and "test-b.log" not in names   # dead pruned
    assert any(j["stack"] == "daemon" for j in jobs)


def test_run_plan_lists_daemon_then_app(tmp_path):
    (tmp_path / "x").mkdir()  # runtime root exists
    res = _svc(tmp_path).start("kiss", apply=False)
    assert res.ok and "[daemon]" in "\n".join(res.details)
    assert any("loraham-kiss-tnc" in d for d in res.details)


def test_start_log_omits_unconfirmed_boilerplate(short_tmp_path, set_call):
    # Radio params aren't echoed by the daemon; the start log stays concise (no verbose
    # "SENT but UNCONFIRMED — a radio param the daemon does not report back …").
    reply = b"STATUS RADIO=READY TXMODE=MANAGED CADWAIT=1500 CADIDLE=250\n"
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply})
    (short_tmp_path / "x").mkdir()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=short_tmp_path))
    set_call(svc)
    text = "\n".join(svc.start("meshcom", apply=True).details)
    assert "UNCONFIRMED" not in text and "does not report it back" not in text
    assert "SF=11 sent" in text                          # concise radio-param line instead


def test_cli_start_same_sequence_as_web(short_tmp_path, set_call):
    # CLI (`lhpc start` -> run_action "start") and web (op=start -> run_action "start") share the
    # SAME _start_impl, so both perform the identical sequence: ensure the daemon (READY) -> apply
    # this stack's radio params -> start the stack's own components.
    reply = b"STATUS RADIO=READY TXMODE=MANAGED CADWAIT=1500 CADIDLE=250\n"
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply})
    (short_tmp_path / "x").mkdir()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=short_tmp_path))
    set_call(svc)
    text = "\n".join(svc.run_action("start", "meshcom", apply=True).details)   # CLI entry point
    i_daemon = text.index("daemon already serving 433")     # 1) daemon ensured READY
    i_params = text.index("SF=11")                          # 2) radio params applied (before app)
    i_stack = text.index("meshcom-bridge")                 # 3) then the stack's own component
    assert i_daemon < i_params < i_stack                    # exact ordering
    assert "CADIDLE=28" in text                             # meshcom's configured timing applied


def test_app_start_brings_up_daemon_when_band_not_served(tmp_path):
    # No CONF socket -> daemon not serving 433 and not running -> it is started first.
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True)       # daemon source present
    binp.write_text("#!/bin/sh\n")        # and its binary is built
    radios_fixture.write(tmp_path)
    res = _svc(tmp_path).start("kiss", apply=True)
    text = "\n".join(res.details)
    assert "start daemon r1 --radio 433" in text


def test_app_start_uses_running_daemon_when_serving_band(tmp_path):
    # CONF socket reachable on 433 + TXMODE already MANAGED (what kiss needs) ->
    # daemon is already serving the band; do NOT (re)start it.
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    reply = b"STATUS RADIO=READY TX=0 TXMODE=MANAGED CADWAIT=1500 CADRSSI=-90\n"
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply})
    (tmp_path / "x").mkdir()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    res = svc.start("kiss", apply=True)
    text = "\n".join(res.details)
    assert "daemon already serving 433" in text
    assert "start daemon" not in text


# --- Area 2: partial dual-band daemon startup -------------------------------------------------

def _daemon_svc(tmp_path, replies):
    import os
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True)
    binp.write_text("#!/bin/sh\nsleep 0.1\n")
    os.chmod(binp, 0o755)
    radios_fixture.write(tmp_path)                       # stage L5: a band's daemon is its radio's
    return ControllerService(system=FakeSystem(unix_replies=radios_fixture.by_radio(replies)).system,
                             paths=Paths(runtime_root=tmp_path))


def _band_starts(details):
    import re
    return set(re.findall(r"start daemon r[0-9]+ --radio (\w+)", "\n".join(details)))


_RDY = b"STATUS RADIO=READY TXMODE=MANAGED CADWAIT=1500 CADIDLE=250\n"
_UNINIT = b"STATUS RADIO=UNINITIALIZED\n"


@pytest.mark.needs_session
def test_dual_band_both_absent_starts_per_band(tmp_path):
    svc = _daemon_svc(tmp_path, {})
    res = svc.start("daemon", apply=True)
    # lhpc NEVER launches --radio both: one --radio <band> instance per band.
    assert _band_starts(res.details) == {"433", "868"}


@pytest.mark.needs_session
def test_dual_band_433_ready_starts_only_868(tmp_path):
    svc = _daemon_svc(tmp_path, {"/fake/state/loraham/loraconf-r1.sock": _RDY})
    text = "\n".join(svc.start("daemon", apply=True).details)
    assert _band_starts([text]) == {"868"}                # ONLY the missing band...
    assert "daemon already serving 433" in text           # ...433 retained, no --radio both
    assert "--radio both" not in text


@pytest.mark.needs_session
def test_dual_band_868_ready_starts_only_433(tmp_path):
    svc = _daemon_svc(tmp_path, {"/fake/state/loraham/loraconf-r2.sock": _RDY})
    text = "\n".join(svc.start("daemon", apply=True).details)
    assert _band_starts([text]) == {"433"}
    assert "daemon already serving 868" in text and "--radio both" not in text


def test_dual_band_reachable_not_ready_fails_without_relaunch(tmp_path):
    # 433 reachable but NOT READY -> fail that band, never relaunch a conflicting instance on it.
    svc = _daemon_svc(tmp_path, {"/fake/state/loraham/loraconf-r1.sock": _UNINIT, "/fake/state/loraham/loraconf-r2.sock": _RDY})
    res = svc.start("daemon", apply=True)
    text = "\n".join(res.details)
    assert not res.ok and "not READY" in text
    assert "start daemon r1 --radio 433" not in text and "--radio both" not in text


def _daemon_svc_owned(tmp_path, replies, owner_band):
    """A _daemon_svc (installed/built daemon) with a RUNNING meshtastic owning `owner_band`."""
    import os
    binp = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    binp.parent.mkdir(parents=True)
    binp.write_text("#!/bin/sh\nsleep 0.1\n")
    os.chmod(binp, 0o755)
    radios_fixture.write(tmp_path)
    svc = ControllerService(system=FakeSystem(unix_replies=radios_fixture.by_radio(replies),
                            cmdlines_data={200: ["meshtasticd"]}).system,
                            paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "meshtastic", owner_band)
    return svc


@pytest.mark.needs_session
def test_daemon_start_skips_band_owned_by_meshtastic(tmp_path):
    # meshtastic owns 868 -> the daemon serves 433 only, reports the skip, and
    # NEVER starts 868 or stops meshtastic (the working band is not taken down).
    svc = _daemon_svc_owned(tmp_path, {}, "868")
    text = "\n".join(svc.start("daemon", apply=True).details)
    assert _band_starts([text]) == {"433"}                       # only the FREE band started
    assert "868 owned by meshtastic" in text                     # skip reported
    assert "start daemon r2 --radio 868" not in text and "--radio both" not in text


@pytest.mark.needs_session
def test_daemon_start_all_bands_owned_is_clean_refusal(tmp_path, monkeypatch):
    # every active band owned by a running radio-direct stack -> clean refusal,
    # NO daemon launch attempted.
    svc = _daemon_svc(tmp_path, {})
    monkeypatch.setattr(type(svc), "_direct_radio_owners",
                        lambda self, bands: {b: "meshtastic" for b in bands if b in ("433", "868")})
    res = svc.start("daemon", apply=True)
    text = "\n".join(res.details)
    assert not res.ok
    assert _band_starts([text]) == set()                         # no start attempted
    assert "all active radio bands are owned" in text


@pytest.mark.needs_session
def test_daemon_start_all_free_serves_both(tmp_path):
    # with no radio-direct owner running, both bands are served as before.
    svc = _daemon_svc(tmp_path, {})
    text = "\n".join(svc.start("daemon", apply=True).details)
    assert _band_starts([text]) == {"433", "868"}
    assert "owned by" not in text


def test_client_single_band_startup_unchanged(tmp_path):
    # A single-band client with its band already served applies once, no daemon relaunch.
    svc = ControllerService(system=FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY}).system,
                            paths=Paths(runtime_root=tmp_path))
    (tmp_path / "x").mkdir()
    text = "\n".join(svc.start("kiss", apply=True).details)
    assert "daemon already serving 433" in text
    assert "start daemon" not in text                     # not relaunched


# --- M5: stop cascade both directions -------------------------------------------------------

def test_daemon_stop_forces_cascade_to_dependents(tmp_path, monkeypatch):
    # Stopping the daemon ALWAYS stops its dependents, even without cascade requested.
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    res = svc.stop("daemon", apply=True)                 # cascade NOT passed
    assert any("dependent] kiss" in d for d in res.details)


def test_client_stop_releases_daemon_only_when_unused(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    voice = svc.stack("voice")
    # daemon reachable on 433
    class _V: reachable = True
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": _V())
    # no other running stack needs the daemon -> release the ACTUAL band it ran on (433)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: [])
    dsid, rel = svc._daemon_bands_to_release(voice, "voice", {"433"})
    assert dsid == "daemon" and rel == ["433"]
    # another 433 stack still depends on the daemon -> do NOT release
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    _, rel2 = svc._daemon_bands_to_release(voice, "voice", {"433"})
    assert rel2 == []
    # stopping the daemon stack itself never "releases" a daemon
    assert svc._daemon_bands_to_release(svc.stack("daemon"), "daemon", {"433"})[1] == []


def test_component_scoped_stop_releases_nothing_shared(tmp_path, monkeypatch):
    """Stopping ONE component leaves its siblings running, so it must not ask "does anything
    else still need the daemon band / this dependency stack?" — that question excludes the
    target's own stack and is only sound when the whole stack stopped. A component stop used
    to release the daemon band and force-cascade the rest of its own stack off the air."""
    svc = _svc(tmp_path)
    asked = []
    monkeypatch.setattr(ControllerService, "_daemon_bands_to_release",
                        lambda self, stk, sid, bands, inst=None: (asked.append(sid), ("daemon", []))[1])
    monkeypatch.setattr(ControllerService, "_dep_stacks_to_release",
                        lambda self, stk, sid: (asked.append(sid), [])[1])
    assert svc.stop("loraham-kiss-serial", apply=True).ok      # component target
    assert asked == []                                          # nothing shared is touched
    assert svc.stop("kiss", apply=True).ok                      # whole-stack target
    assert "kiss" in asked                                      # the release question is asked


def test_daemon_named_by_component_id_still_cascades(tmp_path, monkeypatch):
    """`stop loraham-daemon` must orphan-check exactly like `stop daemon`: the dependent
    lookups see the OWNER STACK, not the raw component id (which matched no stack and silently
    returned no dependents, stopping the daemon under a running KISS TNC)."""
    svc = _svc(tmp_path)
    seen = []
    real = ControllerService.stop_dependents
    monkeypatch.setattr(ControllerService, "stop_dependents",
                        lambda self, t, bands=None: (seen.append(t), real(self, t, bands=bands))[1])
    assert svc.stop("loraham-daemon", apply=True).ok
    assert "daemon" in seen and "loraham-daemon" not in seen


def test_dep_stacks_to_release_selection(tmp_path, monkeypatch):
    """Stopping a client also selects the non-daemon dependency stacks it ALONE was using
    (kiss under graywolf) — running, no other dependent; the daemon is never in the set
    (its release stays band-scoped in _daemon_bands_to_release)."""
    import types

    from lhpc.core.model import RunState
    svc = _svc(tmp_path)
    gw, kiss = svc.stack("graywolf"), svc.stack("kiss")

    def _snap(running):
        comps = {c.id: types.SimpleNamespace(
            run_state=RunState.RUNNING if running else RunState.STOPPED)
            for c in kiss.components}
        return types.SimpleNamespace(stacks=[types.SimpleNamespace(stack=kiss,
                                                                   components=comps)])
    monkeypatch.setattr(ControllerService, "build_snapshot",
                        lambda self, fresh=False: _snap(True))
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: [])
    assert svc._dep_stacks_to_release(gw, "graywolf") == ["kiss"]
    # another running stack still needs kiss -> kept
    monkeypatch.setattr(ControllerService, "stop_dependents",
                        lambda self, t, bands=None: ["someone-else"])
    assert svc._dep_stacks_to_release(gw, "graywolf") == []
    # the stopping client itself never blocks its own release
    monkeypatch.setattr(ControllerService, "stop_dependents",
                        lambda self, t, bands=None: ["graywolf"])
    assert svc._dep_stacks_to_release(gw, "graywolf") == ["kiss"]
    # kiss not running -> nothing to release
    monkeypatch.setattr(ControllerService, "build_snapshot",
                        lambda self, fresh=False: _snap(False))
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: [])
    assert svc._dep_stacks_to_release(gw, "graywolf") == []
    # kiss itself depends only on the daemon -> selects nothing (no recursion fuel)
    monkeypatch.setattr(ControllerService, "build_snapshot",
                        lambda self, fresh=False: _snap(True))
    assert svc._dep_stacks_to_release(kiss, "kiss") == []


def test_client_stop_tears_down_unused_dependency_stack(tmp_path, monkeypatch):
    """Operator stop of a RUNNING graywolf stops the kiss it alone used — internally
    (_operator=False), so the released stack is never tombstoned; only graywolf carries
    the stop intent."""
    from lhpc.core import lifecycle as lcmod
    from lhpc.core.outcomes import CompResult, Outcome
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "_dep_stacks_to_release",
                        lambda self, stk, sid: ["kiss"] if sid == "graywolf" else [])
    # graywolf's own component ACTUALLY stops (the gate: an entirely already-stopped
    # target never releases anything — see the negative test below).
    monkeypatch.setattr(lcmod.Lifecycle, "stop",
                        lambda self, comp, band=None, **_scope: CompResult(
                            component=comp.id, stack="", action="stop",
                            outcome=Outcome.STOPPED, summary="stopped"))
    calls = []
    orig = ControllerService.stop

    def spy(self, target, apply=False, **kw):
        calls.append((target, kw.get("_operator", True)))
        return orig(self, target, apply=apply, **kw)
    monkeypatch.setattr(ControllerService, "stop", spy)
    res = svc.stop("graywolf", apply=True)
    assert ("kiss", False) in calls                              # internal release
    assert any("dependency] kiss" in d for d in res.details)
    intents = svc._stop_intent_stacks()
    assert "graywolf@r1" in intents and not [k for k in intents if k.split("@")[0] in ("kiss", "daemon")]   # K5: per instance


def test_stop_of_not_running_stack_never_releases_dependencies(tmp_path, monkeypatch):
    """AUDIT (High): `stop graywolf` while graywolf is NOT running must not tear down a kiss
    the operator may have started independently — ALREADY_STOPPED alone never releases."""
    import types

    from lhpc.core.model import RunState
    svc = _svc(tmp_path)
    kiss = svc.stack("kiss")

    def fake_snap(self, fresh=False):
        comps = {c.id: types.SimpleNamespace(run_state=RunState.RUNNING)
                 for c in kiss.components}
        return types.SimpleNamespace(stacks=[types.SimpleNamespace(stack=kiss,
                                                                   components=comps)])
    calls = []
    orig = ControllerService.stop

    def spy(self, target, apply=False, **kw):
        calls.append(target)
        return orig(self, target, apply=apply, **kw)
    monkeypatch.setattr(ControllerService, "build_snapshot", fake_snap)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: [])
    monkeypatch.setattr(ControllerService, "stop", spy)
    res = svc.stop("graywolf", apply=True)                       # graywolf is NOT running
    assert res.ok
    assert calls == ["graywolf"]                                 # kiss untouched
    assert not any(r.stack == "kiss" for r in (res.results or ()))


def test_stop_plan_discloses_dependency_and_daemon_collateral(tmp_path, monkeypatch):
    """AUDIT: the dry-run stop plan must name the dependency stacks AND the daemon band the
    stop would also take down — the confirm page hid the collateral entirely."""
    svc = _svc(tmp_path)

    class _V:
        reachable = True
    monkeypatch.setattr(ControllerService, "stack_running", lambda self, t: t == "graywolf")
    monkeypatch.setattr(ControllerService, "_dep_stacks_to_release",
                        lambda self, stk, sid: ["kiss"])
    # kiss is the only current daemon dependent — and it is being released, so the plan
    # must look PAST it and predict the daemon release too.
    monkeypatch.setattr(ControllerService, "stop_dependents",
                        lambda self, t, bands=None: ["kiss"])
    monkeypatch.setattr(ControllerService, "daemon_view", lambda self, b, rid="": _V())
    monkeypatch.setattr(ControllerService, "_operation_bands",
                        lambda self, t, band, radio, op: {"433"})
    res = svc.stop("graywolf", apply=False)
    assert any("[also stops] kiss" in d for d in res.details)
    assert any("[also stops] daemon 433" in d for d in res.details)


# --- M6: band-aware radio conflicts + non-disruptive daemon (re)start -----------------------

_RDY6 = b"STATUS RADIO=READY TXMODE=MANAGED\n"


def test_no_false_conflict_daemon_433_meshtastic_868(tmp_path):
    # daemon serving ONLY 433 (for a 433 client) + meshtastic on 868 must NOT conflict.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["loraham_chat"],
                       300: ["meshtasticd"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6}).system,
        paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "meshtastic", "868")
    assert svc._observed_conflicts() == []


def test_real_conflict_daemon_both_vs_meshtastic_868(tmp_path):
    # daemon serving BOTH + meshtastic on 868 IS a real conflict — on 868 only.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "both"], 300: ["meshtasticd"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6, "/fake/state/loraham/loraconf-r2.sock": _RDY6}).system,
        paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "meshtastic", "868")
    msgs = [c.message for c in svc._observed_conflicts()]
    assert any("loraham.radio.r2" in m for m in msgs)
    assert not any("loraham.radio.r1" in m for m in msgs)


@pytest.mark.needs_session
def test_daemon_restart_does_not_reconfigure_band_in_use(tmp_path):
    # Starting the daemon in FSK must NOT re-apply params to a band already serving a running
    # stack (433 voice stays as-is); only freshly-started bands get this start's params.
    import os
    b = tmp_path / "src" / "loraham-daemon" / "loraham_daemon" / "loraham_daemon"
    b.parent.mkdir(parents=True); b.write_text("#!/bin/sh\nsleep .1\n"); os.chmod(b, 0o755)
    fake = FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["loraham_voice"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "voice", "433")
    for rid in ("r1", "r2"):                              # the SAVED daemon params (Settings): each radio's row
        assert svc.save_daemon_params("daemon", {"MODE": "FSK"}, rid=rid).ok
    res = svc.run_action("start", "daemon", apply=True)
    text = "\n".join(res.details)
    assert "[keep] 433 in use by voice" in text          # 433 left untouched
    assert "daemon already serving 433" in text
    assert not [v for p, v in fake.sent if p.endswith("loraconf-r1.sock") and b"SET " in v]


@pytest.mark.needs_session
def test_second_component_start_keeps_the_launch_bands_config(tmp_path):
    # A stack's OWN running component owns the radio it tuned. Starting a second component of that
    # stack (kiss-serial next to a running kiss-tnc) must not re-apply the stack's daemon params to
    # that band: the app is already up and never re-sends its frequency, so the band default would
    # replace it and the whole stack would go deaf while every status still reads healthy.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["loraham-kiss-tnc"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6}).system,
        paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "kiss", "433")
    res = svc.run_action("start", "loraham-kiss-serial", apply=True)
    text = "\n".join(res.details)
    assert "[keep] 433 already served for 'kiss'" in text
    assert "433: FREQ=" not in text, text          # no radio param sent to the band in use


# --- A1: daemon stop must not orphan dependents ---------------------------------------------

def test_daemon_stop_blocked_by_interactive_dependent(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["chat"])
    res = svc.stop("daemon", apply=True)                     # chat's main is interactive
    assert not res.ok
    dres = [r for r in res.results if r.component == svc.DAEMON_ID]
    assert dres and dres[0].outcome.value == "blocked"       # daemon NOT stopped
    assert any(r.component == "chat" and r.outcome.value == "manual_required" for r in res.results)


def test_daemon_stop_blocked_by_failed_dependent(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    orig = ControllerService.stop
    def fake(self, target, apply=False, cascade=False, band="", release_daemon=True, **kw):
        if target == "kiss":
            return ActionResult(False, "kiss stop NOT verified")
        return orig(self, target, apply=apply, cascade=cascade, band=band)
    monkeypatch.setattr(ControllerService, "stop", fake)
    res = svc.stop("daemon", apply=True)
    assert not res.ok
    dres = [r for r in res.results if r.component == svc.DAEMON_ID]
    assert dres and dres[0].outcome.value == "blocked"


def test_daemon_stop_cascade_stops_dependents_before_daemon(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    res = svc.stop("daemon", apply=True)                     # kiss not running -> stops clean
    order = [r.component for r in res.results]
    assert order.index("kiss") < order.index(svc.DAEMON_ID)  # dependent recorded before daemon
    dres = [r for r in res.results if r.component == svc.DAEMON_ID]
    assert dres and dres[0].outcome.value != "blocked"       # daemon stop attempted


# --- A2: client stop releases the ACTUAL daemon band ----------------------------------------

@pytest.mark.parametrize("stack,band,sock,other", [
    pytest.param("kiss", "868", "/fake/state/loraham/loraconf-r2.sock", "433", id="kiss-ran-on-868"),     # Voice is 433-only
    pytest.param("kiss", "433", "/fake/state/loraham/loraconf-r1.sock", "868", id="kiss-ran-on-433"),
])
def test_client_release_actual_band(tmp_path, stack, band, sock, other):
    svc = ControllerService(system=FakeSystem(
        unix_replies={sock: _RDY6}).system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, stack, band)                       # the band the client actually ran on
    res = svc.stop(stack, apply=True)
    rel = [r for r in res.results if r.component == svc.DAEMON_ID]
    assert rel and band in rel[0].summary and other not in rel[0].summary


def test_daemon_release_failure_makes_client_stop_nonsuccess(tmp_path, monkeypatch):
    svc = ControllerService(system=FakeSystem(
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6}).system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "voice", "433")
    orig = ControllerService.stop
    def fake(self, target, apply=False, cascade=False, band="", release_daemon=True, **kw):
        if target == "daemon":
            return ActionResult(False, "daemon release NOT verified")
        return orig(self, target, apply=apply, cascade=cascade, band=band)
    monkeypatch.setattr(ControllerService, "stop", fake)
    res = svc.stop("voice", apply=True)
    assert not res.ok                                         # release failure -> whole stop fails
    rel = [r for r in res.results if r.component == svc.DAEMON_ID]
    assert rel and rel[0].outcome.value == "unverified"


# --- A3: band-aware daemon locks + blockers -------------------------------------------------

def _msvc(tmp_path, band):
    tmp_path.mkdir(parents=True, exist_ok=True)      # K6: the runtime root exists (the gone band marker's write made it)
    svc = ControllerService(system=FakeSystem(cmdlines_data={200: ["meshtasticd"]}).system,
                            paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "meshtastic", band)
    return svc


def test_same_band_meshtastic_blocks_daemon_start(tmp_path):
    svc = _msvc(tmp_path, "868")
    assert any("r2" in bl["resource"] for bl in svc.run_blockers("daemon", radio="868"))


def test_opposite_band_meshtastic_permits_daemon_start(tmp_path):
    svc = _msvc(tmp_path, "868")
    assert svc.run_blockers("daemon", radio="433") == []


def test_radio_both_arbitrates_away_the_owned_band(tmp_path):
    # a serve-all/both daemon start ARBITRATES an owned band away and serves only the free
    # band — it never blocks or stops a running radio-direct owner (symmetric with meshtastic start
    # stopping the daemon band). An EXPLICIT single-band request still conflicts (tests above).
    assert not any("r2" in bl["resource"]
                   for bl in _msvc(tmp_path, "868").run_blockers("daemon", radio="both"))
    assert _msvc(tmp_path, "868")._daemon_arbitrated_bands("both") == (["433"], {"868": "meshtastic"})
    assert not any("r1" in bl["resource"]
                   for bl in _msvc(tmp_path, "433").run_blockers("daemon", radio="both"))
    assert _msvc(tmp_path, "433")._daemon_arbitrated_bands("both") == (["868"], {"433": "meshtastic"})


def test_explicit_single_band_request_is_never_arbitrated_away(tmp_path):
    # `--radio 868` while meshtastic owns 868 is an EXPLICIT request — it must still conflict
    # (surfaced as a blocker), not be silently skipped.
    svc = _msvc(tmp_path, "868")
    assert svc._daemon_arbitrated_bands("868") == (["868"], {})
    assert any("r2" in bl["resource"] for bl in svc.run_blockers("daemon", radio="868"))


def test_daemon_start_lock_keys_track_radio_mode(tmp_path):
    svc = _svc(tmp_path)
    r433 = [k for k in svc._operation_resource_keys("daemon", radio="433") if "radio" in k]
    rboth = [k for k in svc._operation_resource_keys("daemon", radio="both") if "radio" in k]
    assert r433 == ["loraham.radio.r1"]
    assert rboth == ["loraham.radio.r1", "loraham.radio.r2"]


def test_daemon_perband_stop_locks_band_and_both_collateral(tmp_path):
    _RDY = b"STATUS RADIO=READY TXMODE=MANAGED\n"
    # separate per-band instances: stopping 433 locks only 433
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={10: ["loraham_daemon", "--radio", "433", "--id", "r1"], 11: ["loraham_daemon", "--radio", "868", "--id", "r2"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY, "/fake/state/loraham/loraconf-r2.sock": _RDY}).system,
        paths=Paths(runtime_root=tmp_path))
    assert svc._operation_bands("daemon", band="433", op="stop") == {"433"}
    # ONE --radio both process serves both: stopping via 433 is collateral for 868 -> lock both
    svc2 = ControllerService(system=FakeSystem(
        cmdlines_data={20: ["loraham_daemon", "--radio", "both"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY, "/fake/state/loraham/loraconf-r2.sock": _RDY}).system,
        paths=Paths(runtime_root=tmp_path))
    assert svc2._operation_bands("daemon", band="433", op="stop") == {"433", "868"}


# --- A4: no-side-effect Start for already-healthy targets -----------------------------------

def _healthy_kiss(tmp_path):
    _RDY = b"STATUS RADIO=READY TXMODE=MANAGED\n"
    return ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"],
                       200: ["loraham-kiss-tnc", "--config", "X"]},
        listeners=[_KISS_LISTENER], unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY}).system,
        paths=Paths(runtime_root=tmp_path))


def test_healthy_client_start_sends_no_daemon_set(tmp_path, set_call):
    svc = _healthy_kiss(tmp_path)
    set_call(svc)
    res = svc.start("kiss", apply=True)
    assert res.ok and all(r.outcome.value == "already_healthy" for r in res.results)
    assert not any("sent" in d.lower() or "serving" in d for d in res.details)   # no CONF SET


def test_healthy_start_with_saved_fsk_sends_no_set(tmp_path, set_call):
    svc = _healthy_kiss(tmp_path)
    set_call(svc)
    cfgmod.save_stack_config(svc._paths, "kiss", {"dp_MODE": "FSK"}, inst=commands.Instance("r1"))     # saved by an older LHPC
    svc._invalidate_config()
    res = svc.start("kiss", apply=True)
    assert res.ok and all(r.outcome.value == "already_healthy" for r in res.results)
    assert not any("MODE" in d or "sent" in d.lower() for d in res.details)       # FSK not applied


def test_stopped_client_with_ready_daemon_applies_before_launch(tmp_path, set_call):
    _RDY = b"STATUS RADIO=READY TXMODE=MANAGED\n"
    svc = ControllerService(system=FakeSystem(       # daemon ready 433; kiss NOT running
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY}).system, paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    res = svc.start("kiss", apply=True)
    text = "\n".join(res.details)
    assert "daemon already serving 433" in text and "sent" in text.lower()        # params applied
    kiss_line = next((i for i, d in enumerate(res.details) if "loraham-kiss-tnc" in d), None)
    apply_line = next((i for i, d in enumerate(res.details) if "sent" in d.lower()), None)
    assert apply_line is not None and kiss_line is not None and apply_line < kiss_line  # before launch


# --- topology-based lifecycle band resolution -------------------------------------------

_RDYP1 = b"STATUS RADIO=READY TXMODE=MANAGED\n"


def _keys(svc, op, target, band="", radio=""):
    return svc._lifecycle_lock_keys(op, target, band=band, radio=radio)


def test_per_band_daemon_stop_locks_only_dependents_that_can_run_on_that_band(tmp_path):
    # Stopped dependents stay locked (none may start mid-cascade), but a 433-only client is no
    # part of an 868 stop: locking it made the stop refuse "busy" whenever one was starting.
    keys = _svc(tmp_path)._lifecycle_lock_keys("stop", "daemon", band="868", cascade=True)
    assert {"lifecycle.meshcore", "lifecycle.kiss"} <= set(keys)
    assert not {"lifecycle.chat", "lifecycle.meshcom", "claim.loraham.radio.r1"} & set(keys)
    # a whole-daemon stop, and an 868 stop whose process also serves 433, still lock them
    assert "lifecycle.chat" in _svc(tmp_path)._lifecycle_lock_keys("stop", "daemon", cascade=True)
    both = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "both"]}).system,
        paths=Paths(runtime_root=tmp_path))
    assert "lifecycle.chat" in both._lifecycle_lock_keys("stop", "daemon", band="868", cascade=True)


def test_voice_868_stop_locks_only_868(tmp_path):
    svc = _svc(tmp_path); launch_band_fixture.set_launch_band(svc, "voice", "868")
    keys = _keys(svc, "stop", "voice")
    assert "claim.loraham.radio.r2" in keys and "claim.loraham.radio.r1" not in keys


def test_kiss_868_restart_locks_868(tmp_path):
    svc = _svc(tmp_path); launch_band_fixture.set_launch_band(svc, "kiss", "868")
    assert "claim.loraham.radio.r2" in _keys(svc, "restart", "kiss", band="868")


def test_kiss_433_restart_to_868_locks_both(tmp_path):
    svc = _svc(tmp_path); launch_band_fixture.set_launch_band(svc, "kiss", "433")     # Voice is 433-only
    keys = _keys(svc, "restart", "kiss", band="868")
    assert "claim.loraham.radio.r1" in keys and "claim.loraham.radio.r2" in keys


def _daemon_both(tmp_path, socks):
    return ControllerService(system=FakeSystem(
        cmdlines_data={20: ["loraham_daemon", "--radio", "both"]}, unix_replies=socks).system,
        paths=Paths(runtime_root=tmp_path))


def test_daemon_both_restart_to_433_locks_both(tmp_path):
    svc = _daemon_both(tmp_path, {"/fake/state/loraham/loraconf-r1.sock": _RDYP1, "/fake/state/loraham/loraconf-r2.sock": _RDYP1})
    keys = _keys(svc, "restart", "daemon", radio="433")
    assert "claim.loraham.radio.r1" in keys and "claim.loraham.radio.r2" in keys


def test_daemon_both_perband_stop_locks_both_even_if_socket_down(tmp_path):
    svc = _daemon_both(tmp_path, {"/fake/state/loraham/loraconf-r1.sock": _RDYP1})   # 868 socket unreachable
    assert svc._operation_bands("daemon", band="433", op="stop") == {"433", "868"}


def test_whole_daemon_stop_locks_process_served_band_socket_down(tmp_path):
    svc = _daemon_both(tmp_path, {"/fake/state/loraham/loraconf-r1.sock": _RDYP1})   # 868 socket unreachable
    assert svc._operation_bands("daemon", op="stop") == {"433", "868"}


def _spy_stop(monkeypatch):
    calls = []
    orig = ControllerService.stop
    def spy(self, target, apply=False, cascade=False, band="", release_daemon=True, **kw):
        calls.append((target, band, release_daemon))
        return orig(self, target, apply=apply, cascade=cascade, band=band,
                    release_daemon=release_daemon, **kw)
    monkeypatch.setattr(ControllerService, "stop", spy)
    return calls


def test_daemon_cascade_no_nested_daemon_release(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    calls = _spy_stop(monkeypatch)
    assert svc.stop("daemon", apply=True).ok
    assert ("kiss", "", False) in calls                       # dependent stopped WITHOUT release
    assert len([c for c in calls if c[0] == "daemon"]) == 1   # outer daemon stop, exactly once


def test_daemon_cascade_both_bands_no_inner_release(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss", "meshcore"])
    calls = _spy_stop(monkeypatch)
    assert svc.stop("daemon", apply=True).ok
    assert all(rd is False for (t, b, rd) in calls if t in ("kiss", "meshcore"))  # no inner release
    assert len([c for c in calls if c[0] == "daemon"]) == 1


def test_standalone_client_releases_daemon_once(tmp_path, monkeypatch):
    svc = ControllerService(system=FakeSystem(
        unix_replies={"/fake/state/loraham/loraconf-r2.sock": _RDYP1}).system, paths=Paths(runtime_root=tmp_path))
    launch_band_fixture.set_launch_band(svc, "kiss", "868")                      # Voice is 433-only
    calls = _spy_stop(monkeypatch)
    assert svc.stop("kiss", apply=True).ok
    assert [c for c in calls if c[0] == "daemon"] == [("daemon", "868", True)]   # released once, on 868


def test_no_false_conflict_meshcom433_meshtastic868_without_marker(tmp_path):
    # Reported bug: MeshCom(433) + Meshtastic(868) showed false conflicts on BOTH bands when the
    # meshtastic running-band marker was absent (it kept both radio claims). It must limit to 868.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["meshtasticd"],
                       300: ["qemu-system-arm"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDYP1}).system,   # daemon serves only 433
        paths=Paths(runtime_root=tmp_path))
    # deliberately NO meshtastic running-band marker set
    assert svc._observed_conflicts() == []


# --- AU: process-topology truth + no-side-effect lifecycle ----------------------------------

def test_dead_conf_433_process_blocks_replacement_daemon(tmp_path):
    # observed --radio 433 with unreachable CONF -> a replacement 433 daemon is NOT launched.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={10: ["loraham_daemon", "--radio", "433", "--id", "r1"]}).system,   # no 433 socket = CONF down
        paths=Paths(runtime_root=tmp_path))
    res = svc.run_action("start", "daemon", apply=True)
    assert any("still holds the radio" in d and "433" in d for d in res.details)
    assert any("lhpc stack restart daemon@r1" in d for d in res.details), res.details      # the way out it names
    assert not any("start daemon" in d and "--radio 433" in d for d in res.details)


def test_dead_conf_868_of_both_blocks_868_daemon_and_direct_stack(tmp_path):
    # --radio both with 868 CONF down still claims 868.
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={20: ["loraham_daemon", "--radio", "both"], 200: ["meshtasticd"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDYP1}).system,          # 868 CONF down
        paths=Paths(runtime_root=tmp_path))
    assert "868" in svc._daemon_claimed_bands()
    # meshtastic@r2 on the direct driver (an unsaved SPI-model radio reads backend spi; a band caller reads daemon)
    m2 = instances.copy_of(svc, "meshtastic", "r2")[0]
    assert any("r2" in b["resource"] for b in svc.run_blockers("meshtastic", inst=m2))   # blocks direct-SPI 868
    launch_band_fixture.set_launch_band(svc, "meshtastic", "868")
    assert any("loraham.radio.r2" in c.message for c in svc._observed_conflicts())  # true conflict


def test_independent_433_868_daemons_non_conflicting(tmp_path):
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={30: ["loraham_daemon", "--radio", "433", "--id", "r1"], 31: ["loraham_daemon", "--radio", "868", "--id", "r2"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDYP1, "/fake/state/loraham/loraconf-r2.sock": _RDYP1}).system,
        paths=Paths(runtime_root=tmp_path))
    assert svc._observed_conflicts() == []


def test_perband_daemon_stop_blocks_unknown_band_dependent(tmp_path):
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={20: ["loraham_daemon", "--radio", "both"], 300: ["loraham-kiss-tnc"]},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDYP1, "/fake/state/loraham/loraconf-r2.sock": _RDYP1}).system,
        paths=Paths(runtime_root=tmp_path))
    # kiss running, band-switchable, NO marker -> per-band stop is blocked, stops nothing
    res = svc.stop("daemon", apply=True, band="433")
    assert not res.ok
    assert any(r.component == "kiss" and r.outcome.value == "blocked" for r in res.results)


def test_whole_daemon_stop_cascades_unknown_band_dependent(tmp_path, monkeypatch):
    # a whole-daemon stop (no band) still cascades a markerless dependent normally.
    svc = _svc(tmp_path)
    monkeypatch.setattr(ControllerService, "stop_dependents", lambda self, t, bands=None: ["kiss"])
    res = svc.stop("daemon", apply=True)              # band="" -> whole daemon
    assert "unknown active band" not in (res.summary or "")
    assert any(r.component == "kiss" for r in res.results)


def test_healthy_start_stop_owners_stops_no_owner(tmp_path, monkeypatch, set_call):
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"],
                       200: ["loraham-kiss-tnc", "--config", "X"]},
        listeners=[_KISS_LISTENER], unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDYP1}).system,
        paths=Paths(runtime_root=tmp_path))
    calls = _spy_stop(monkeypatch)
    set_call(svc)
    res = svc.start("kiss", apply=True, stop_owners=True)
    assert res.ok and all(r.outcome.value == "already_healthy" for r in res.results)
    assert calls == []                                # no owner stopped


def test_default_restart_locks_only_launch_band(tmp_path):
    svc = _svc(tmp_path); launch_band_fixture.set_launch_band(svc, "kiss", "868")
    # emulate restart()'s pre-guard band resolution:
    rband = svc._effective_band("kiss", "")
    keys2 = [k for k in svc._lifecycle_lock_keys("restart", "kiss", band=rband) if "radio" in k]
    assert keys2 == ["claim.loraham.radio.r2"]        # only the running band


# --- a cross-stack chain member already up on the OTHER band ------------------

def _band_svc(set_call, tmp_path, cmdlines, socks, bands):
    from lhpc.core import config as _cfg
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=FakeSystem(cmdlines_data=cmdlines, unix_replies=socks).system,
                            paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")
    svc._invalidate_config()
    set_call(svc)                    # the plan enforces the saved identity
    for sid, b in bands.items():
        launch_band_fixture.set_launch_band(svc, sid, b)
    return svc


_D433 = {100: ["loraham_daemon", "--radio", "433", "--id", "r1"], 200: ["/x/loraham-kiss-tnc", "--config", "c"]}
_S433 = {"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}


def test_k8d_graywolf_on_the_other_radio_brings_its_own_kiss_there(tmp_path, set_call, monkeypatch):
    """K8d item 3 (13.5: a chain member takes the dependent's radio) replaces the band rule's refusal here: with
    kiss@r1 live on 433, graywolf@r2 is NOT refused — its plan starts its own TNC on 868 (kiss@r2), its daemon on 868,
    never "already healthy" on r1's TNC (the 0.13 failure the band rule guarded: graywolf on 868 talking to a 433
    TNC). The band rule stays for a start without an instance."""
    monkeypatch.setattr("lhpc.core.instances.running_keys", lambda svc, sid: {"kiss": ["kiss@r1"]}.get(sid, []))   # the running instance (no record here)
    svc = _band_svc(set_call, tmp_path, _D433, _S433, {"kiss": "433"})
    assert svc.launch_band("kiss", "") == "433" and svc._band_owner_is_up("kiss")
    res = svc.run_action("start", "graywolf", band="868", apply=False)
    assert res.ok is True and res.summary == "Run plan for 'graywolf@r2': 3 component(s) in order.", res.summary
    assert res.details == ["  [daemon] start/ensure --radio 868, TXMODE=MANAGED", "  [start] loraham-kiss-tnc (band 868)",
                           "  [start] graywolf (band 868)"], res.details


def test_the_dependency_band_rule_does_not_block_the_matching_band(tmp_path, set_call):
    """The rule must fire on a MISMATCH only — blocking a start onto the band the chain already
    serves would make the normal case (add graywolf to a running 433 chain) impossible."""
    svc = _band_svc(set_call, tmp_path, _D433, _S433, {"kiss": "433"})
    assert svc.run_action("start", "graywolf", band="433", apply=False).ok is True
    # ... and with nothing running, either band is free.
    idle = _band_svc(set_call, tmp_path / "idle", {}, {}, {})
    assert idle.run_action("start", "graywolf", band="868", apply=False).ok is True


def test_a_bandless_start_is_judged_on_the_band_it_will_actually_use(tmp_path, set_call):
    """REVIEW-FOUND: the rule was gated on an EXPLICIT band, but the CLI has no band flag — a
    bandless `lhpc stack start graywolf@r1` resolves to the declared primary (433) and sailed past
    the gate straight into the cross-band state the rule refuses. (The first version of this
    test masked the hole by putting kiss on 433, the one band that cannot mismatch the primary.)
    The rule now judges the RESOLVED band: mismatch refused, match untouched."""
    # kiss live on 868 (r2), graywolf's primary is 433: the bandless start resolves to graywolf@r1 (K8d item 3, 13.5),
    # whose own TNC is started on 433, r2's chain untouched.
    _D868 = {100: ["loraham_daemon", "--radio", "868", "--id", "r2"],
             200: ["/x/loraham-kiss-tnc", "--config", "c"]}
    _S868 = {"/fake/state/loraham/loraconf-r2.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}
    svc = _band_svc(set_call, tmp_path, _D868, _S868, {"kiss": "868"})
    res = svc.run_action("start", "graywolf", apply=False)
    assert res.ok is True and res.summary == "Run plan for 'graywolf@r1': 3 component(s) in order.", res.summary
    assert "  [start] loraham-kiss-tnc (band 433)" in res.details, res.details
    # kiss live on the band the bandless start resolves to -> nothing to refuse.
    svc2 = _band_svc(set_call, tmp_path / "match", _D433, _S433, {"kiss": "433"})
    assert svc2.run_action("start", "graywolf", apply=False).ok is True


def test_restart_is_refused_by_the_dependency_band_rule_before_its_stop(tmp_path, set_call):
    """REVIEW-FOUND: the dependency band refusal fired only inside the start path, and restart
    preflighted only params/identity — so an applied restart STOPPED the stack and then had its
    start refused, degrading restart to stop-only and leaving the stack down (the exact outcome
    the _restart_impl docstring promises cannot happen). The rule now runs in restart's
    preflight, before anything is stopped."""
    from lhpc.core.config import save_operator_config
    _D868 = {100: ["loraham_daemon", "--radio", "868", "--id", "r2"],
             200: ["/x/loraham-kiss-tnc", "--config", "c"]}
    _S868 = {"/fake/state/loraham/loraconf-r2.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}
    svc = _band_svc(set_call, tmp_path, _D868, _S868, {"kiss": "868", "graywolf": "433"})
    save_operator_config(svc._paths, "XX0XXA")
    svc._invalidate_config()

    res = svc.restart("graywolf", apply=True)
    assert res.ok is False
    assert "kiss" in res.summary and "868" in res.summary and "433" in res.summary
    # Refused BEFORE the stop: no stop results attached, and the running-band marker —
    # which a verified stop clears — is untouched.
    assert not res.results
    assert svc.launch_band("graywolf", "") == "433"


# ---- restart cascade is ONE contract (plan, lock bundle, stop leg) -------------------

def _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch):
    """A NON-daemon provider (kiss) with a live dependent (graywolf) on the 433 chain. graywolf's
    liveness is asserted through `stop_dependents` (the same seam the daemon-cascade tests use):
    a fake process is not an LHPC-owned launch, so the snapshot alone never reads it RUNNING."""
    from lhpc.core.probes.backends import Listener
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"],
                       200: ["/x/loraham-kiss-tnc", "--config", "c"]},
        listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8001, inode=1)],
        owners={1: 200},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": _RDY6}).system,
        paths=Paths(runtime_root=tmp_path))
    set_call(svc)
    monkeypatch.setattr(type(svc), "stop_dependents",
                        lambda self, t, bands=None: ["graywolf"] if t == "kiss" else [])
    return svc


def _spy_life_stops(monkeypatch):
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.outcomes import CompResult, Outcome
    stopped = []
    monkeypatch.setattr(Lifecycle, "stop",
                        lambda self, comp, band="", **_scope: stopped.append(comp.id) or CompResult(
                            comp.id, "stop", Outcome.STOPPED, "", "stopped (stub)"))
    return stopped


def test_restart_of_a_non_daemon_provider_discloses_its_dependents(tmp_path, monkeypatch, set_call):
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    assert "graywolf" in svc._dependents_of("kiss")                        # precondition
    plan = svc.restart("kiss", apply=False)
    assert plan.ok and plan.data.get("dependents") == ["graywolf"]
    assert any("graywolf" in d for d in plan.details)                     # disclosed either way
    # the lock bundle of a CASCADING restart covers the dependent; a plain one does not
    keys_c = svc._lifecycle_lock_keys("restart", "kiss", cascade=True)
    keys_p = svc._lifecycle_lock_keys("restart", "kiss")
    assert "lifecycle.graywolf" in keys_c and "lifecycle.graywolf" not in keys_p


@pytest.mark.slow
def test_restart_cascade_consent_reaches_the_stop_leg(tmp_path, monkeypatch, set_call):
    # AUDIT-FOUND: the confirmation asked "Stop dependents & restart", then the stop leg ran with
    # cascade=False (masked by the daemon, whose stop cascades on its own). A confirmed cascade
    # must stop the dependent; an unconfirmed restart must leave it alone — like `stop`.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    res = svc.restart("kiss", apply=True, cascade=True)
    assert "graywolf" in stopped and "loraham-kiss-tnc" in stopped
    assert stopped.index("graywolf") < stopped.index("loraham-kiss-tnc")   # dependent first
    assert any("dependent] graywolf" in d for d in res.details)            # ...and the result says so
    stopped.clear()
    assert not svc.restart("kiss", apply=True).ok  # the stubbed stop leaves kiss without a band: the restart aborts
    assert "loraham-kiss-tnc" in stopped and "graywolf" not in stopped
    # the same consent travels through run_action (the web/CLI dispatch)
    stopped.clear()
    assert not svc.run_action("restart", "kiss", apply=True, cascade=True).ok  # the stubbed stop leaves kiss without a band: the restart aborts
    assert "graywolf" in stopped


def test_restart_plan_predicts_exactly_what_its_apply_does_with_dependents(tmp_path, monkeypatch, set_call):
    # the dry run rendered "[stop] graywolf" whatever `cascade` was, so the CLI (which
    # has no cascade option) promised a stop its apply never performed. Plan and apply now take
    # the same decision; the dependent set stays in `data` for the web's confirmation.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    plain = svc.restart("kiss", apply=False)
    assert plain.data["dependents"] == ["graywolf"]
    assert not any("[stop] graywolf" in d for d in plain.details)
    assert any("[running dependent] graywolf" in d for d in plain.details)
    cascading = svc.restart("kiss", apply=False, cascade=True)
    assert cascading.data["dependents"] == ["graywolf"]
    assert any("[stop] graywolf" in d for d in cascading.details)
    # ...and the apply matches each prediction
    stopped = _spy_life_stops(monkeypatch)
    assert not svc.restart("kiss", apply=True).ok  # the stubbed stop leaves kiss without a band: the restart aborts
    assert "graywolf" not in stopped
    stopped.clear()
    assert not svc.restart("kiss", apply=True, cascade=True).ok  # the stubbed stop leaves kiss without a band: the restart aborts
    assert "graywolf" in stopped
    # run_action carries one value to both halves — what the CLI's plan→apply flow relies on
    assert not any("[stop] graywolf" in d for d in svc.run_action("restart", "kiss").details)
    assert any("[stop] graywolf" in d
               for d in svc.run_action("restart", "kiss", cascade=True).details)


# ---- restart preflights the start's refusals BEFORE its stop (CR1-2) -------------------------

def _blockers_until_a_stop(monkeypatch, stopped, holders):
    """`run_blockers` reporting `holders` while nothing has been stopped yet, none afterwards."""
    monkeypatch.setattr(ControllerService, "run_blockers",
                        lambda self, t, band="", radio="", inst=None: [] if stopped else [
                            {"resource": "loraham.radio.r1", "holder": h, "holder_stack": s}
                            for h, s in holders])


def test_restart_refuses_run_blockers_before_its_stop(tmp_path, monkeypatch, set_call):
    # The blocker refusal came from the nested start, after the stop: the restart left kiss down.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    assert svc.stack_of("meshtastic") == "meshtastic"
    _blockers_until_a_stop(monkeypatch, stopped, [("meshtastic", "meshtastic")])
    res = svc.restart("kiss", apply=True)
    assert res.ok is False and "must be stopped first" in res.summary
    assert not res.results and stopped == []
    # with the owners' consent the restart proceeds to its stop
    res = svc.restart("kiss", apply=True, stop_owners=True)
    assert "must be stopped first" not in res.summary
    assert "loraham-kiss-tnc" in stopped


def test_restart_plan_does_not_refuse_for_a_resource_holder_its_apply_refuses(
        tmp_path, monkeypatch, set_call):
    # CHARACTERIZATION of the policy (plan v3): blockers refuse a restart only on apply without
    # `stop_owners`. The dry run, like the start plan, lists them for the owner-confirm flow
    # (web *Stop owner(s) & restart*) instead of refusing.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    _blockers_until_a_stop(monkeypatch, stopped, [("meshtastic", "meshtastic")])
    plan = svc.restart("kiss", apply=False)
    assert plan.ok is True and "must be stopped first" not in plan.summary
    assert [b["holder_stack"] for b in plan.data["blockers"]] == ["meshtastic"]
    assert stopped == []
    applied = svc.restart("kiss", apply=True)
    assert applied.ok is False and "meshtastic@r1 must be stopped first" in applied.summary
    assert not applied.results and stopped == []


def test_restart_refuses_an_ambiguous_saved_value_before_its_stop(tmp_path, monkeypatch, set_call):
    # The ambiguity was judged only by the nested start, after the stop: the restart stopped kiss
    # and only then refused. It is now refused with the stack left up, plan and apply alike.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    msg = ("run parameter 'x' is ambiguous — declared by more than one component and stored "
           "only as a flat value; set a component-scoped value for 'loraham-kiss-tnc'")
    seen = []
    monkeypatch.setattr(ControllerService, "_config_ambiguity",
                        lambda self, t, order, band="", inst=None: seen.append(list(stopped)) or msg)
    res = svc.restart("kiss", apply=True)
    assert res.ok is False and res.summary == f"Cannot restart 'kiss': {msg}"
    assert seen and seen[0] == []                               # judged before any stop
    assert not res.results and stopped == []
    assert svc.restart("kiss", apply=False).summary == res.summary


def test_restart_preflight_ignores_holders_its_own_stop_releases(tmp_path, monkeypatch, set_call):
    # A running optional component of kiss itself and a dependent the stop cascades are down
    # after the stop leg: they must not refuse the restart before it. A dependent the restart
    # leaves running still does.
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    assert svc.stack_of("loraham-kiss-serial") == "kiss"
    assert svc.stack_of("graywolf") == "graywolf"
    assert svc._stop_impl("kiss", apply=False, cascade=True).data["dependents"] == ["graywolf"]
    _blockers_until_a_stop(monkeypatch, stopped,
                           [("loraham-kiss-serial", "kiss"), ("graywolf", "graywolf")])
    calls = []
    real = ControllerService._stop_impl
    monkeypatch.setattr(ControllerService, "_stop_impl",
                        lambda self, t, apply=False, cascade=False, band="", **kw:
                        calls.append((apply, band)) or real(self, t, apply=apply,
                                                            cascade=cascade, band=band, **kw))
    res = svc.restart("kiss", apply=True, cascade=True)
    assert "must be stopped first" not in res.summary
    assert "graywolf" in stopped
    planned = [b for a, b in calls if not a]
    applied = [b for a, b in calls if a]
    assert planned and applied and planned[0] == applied[0]   # the exclusion judged the stop's band
    stopped.clear()
    res = svc.restart("kiss", apply=True)
    assert res.ok is False
    assert res.next_commands == ["lhpc stack stop graywolf@r1"]   # own-stack holder excluded
    assert not res.results and stopped == []


@pytest.mark.parametrize("seam, value, needle", [
    ("gps_block", ("the global position source is invalid (x) — fix it or set it to off",
                   ["lhpc gps"]), "position source is invalid"),
    ("radio_mode_block", "requires the 433 MHz radio — radio mode is 868-only; change it in "
                         "the daemon Hardware settings", "requires the 433 MHz radio"),
])
def test_restart_refuses_gps_and_radio_mode_before_its_stop(tmp_path, monkeypatch, set_call,
                                                            seam, value, needle):
    # GPS and radio mode were checked only by the nested start, after the stop: the restart
    # stopped kiss and then reported "Restarted 'kiss'. Cannot start …".
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    stopped = _spy_life_stops(monkeypatch)
    monkeypatch.setattr(ControllerService, seam, lambda self, t, *_inst: value)
    res = svc.restart("kiss", apply=True)
    assert res.ok is False and res.summary.startswith("Cannot restart 'kiss':")  # rule-10: no typed reason in this result; the sentence's lead names the refusal
    assert needle in res.summary
    assert not res.results and stopped == []
    assert svc.restart("kiss", apply=False).summary == res.summary


@pytest.mark.parametrize("band", ["433", ""])
def test_restart_plan_and_apply_preflight_one_band(tmp_path, monkeypatch, set_call, band):
    svc = _kiss_with_graywolf_running(set_call, tmp_path, monkeypatch)
    _spy_life_stops(monkeypatch)
    assert svc.stack_bands("kiss")                          # band-switchable
    seen = []
    real = ControllerService._start_preflight_refusal
    def spy(self, target, order, b, radio, op, **kw):
        if op == "restart":
            seen.append(b)
        return real(self, target, order, b, radio, op, **kw)
    monkeypatch.setattr(ControllerService, "_start_preflight_refusal", spy)
    assert svc.restart("kiss", apply=False, band=band).ok
    assert not svc.restart("kiss", apply=True, band=band).ok  # the stubbed stop leaves kiss without a band: the restart aborts
    assert len(seen) == 2 and seen[0] == seen[1] == svc.operation_band("kiss", band)


def test_an_advisory_claim_never_blocks_a_start(tmp_path):
    """F-M2: meshcore-cli and meshcore-webui claim the node's one Companion slot, ADVISORY on both
    sides (model.py: shown as a conflict, arbitrated at runtime by the WebUI yielding to the CLI's
    lock). Admission must not refuse the CLI while the WebUI runs."""
    from lhpc.core.model import RunState
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    fake = FakeSystem(cmdlines_data={300: [f"{tmp_path}/src/meshcore-webui/backend/.venv/bin/python", "-m", "uvicorn", "app.main:app"]})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    webui = svc.build_snapshot().stack("meshcore").components["meshcore-webui"]
    assert webui.run_state in (RunState.RUNNING, RunState.DEGRADED)       # the premise: it runs
    assert [b for b in svc.run_blockers("meshcore-cli")
            if b["resource"] == "meshcore.companion-client"] == []


def test_a_non_advisory_exclusive_claim_still_blocks(tmp_path):
    # The guard beside F-M2: meshtastic and rns both claim the raw SPI bus EXCLUSIVELY and NOT
    # advisory, so a running meshtasticd still refuses reticulum on it.
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    fake = FakeSystem(cmdlines_data={301: ["meshtasticd"]})
    radios_fixture.write(tmp_path)
    radios_fixture.reticulum_backend(tmp_path, ["r2"])                 # the direct-SPI node (B1): its SPI claims
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    assert any(b["resource"] == "spi.bus.0.unlocked" and b["holder"] == "meshtastic"
               for b in svc.run_blockers("reticulum", "868", "", instances.copy_of(svc, "reticulum", "r2")[0]))


# --- the shared-SPI warning (docs/architecture.md, SPI policy: "allow, but warn") ------------

def _dsvc(tmp_path, radio):
    """The daemon running and serving `radio` (its command line), nothing else running."""
    return ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", radio]},
        unix_replies={f"/fake/state/loraham/loraconf{radio}.sock": _RDY6}).system,
        paths=Paths(runtime_root=tmp_path))


def test_meshtastic_868_beside_the_daemon_on_433_is_warned(tmp_path):
    from lhpc.core.service_lifecycle_ops import SPI_SHARED_WARNING
    svc = _dsvc(tmp_path, "433")
    m2 = instances.copy_of(svc, "meshtastic", "r2")[0]        # unsaved on an SPI-model radio: backend spi
    assert svc._spi_shared_warning("meshtastic", band="868", inst=m2) == SPI_SHARED_WARNING
    assert svc.save_config_bundle(
        "meshtastic", values={"node_name": "Field Node", "node_short": "FN1"}, inst=m2).ok
    plan = svc.start("meshtastic", band="868", inst=m2)
    assert f"  [warning] {SPI_SHARED_WARNING}" in plan.details, plan.details


def test_the_daemon_on_433_beside_meshtastic_868_is_warned(tmp_path):
    from lhpc.core.service_lifecycle_ops import SPI_SHARED_WARNING
    svc = _msvc(tmp_path, "868")
    assert svc._spi_shared_warning("daemon", radio="433") == SPI_SHARED_WARNING
    plan = svc.start("daemon", band="433")
    assert f"  [warning] {SPI_SHARED_WARNING}" in plan.details, plan.details


def test_no_other_pair_is_warned(tmp_path):
    # meshtastic on 433 with the daemon on 868, both directions; and the Reticulum node, which
    # takes the daemon's spi0.lock (it claims `spi.bus.0` too), beside the daemon on 433.
    assert _dsvc(tmp_path / "a", "868")._spi_shared_warning("meshtastic", band="433") is None
    assert _msvc(tmp_path / "b", "433")._spi_shared_warning("daemon", radio="868") is None
    assert _dsvc(tmp_path / "c", "433")._spi_shared_warning("reticulum", band="868") is None
    plan = _msvc(tmp_path / "d", "433").start("daemon", band="868")
    assert plan.ok, plan.summary
    assert not any("[warning]" in d for d in plan.details), plan.details


def test_a_failed_start_beside_the_other_side_is_not_warned(tmp_path):
    """The pair is side by side only once the new side came up: a FAILED applied start (here the
    started side cannot run on this box) carries no warning, in either direction. The plan's line
    stays: a plan has no outcome yet."""
    res = _msvc(tmp_path / "a", "868").start("daemon", band="433", apply=True)
    assert not res.ok and not any("[warning]" in d for d in res.details), res.details
    svc = _dsvc(tmp_path / "b", "433")
    assert svc.save_config_bundle(
        "meshtastic", values={"node_name": "Field Node", "node_short": "FN1"}).ok
    res = svc.start("meshtastic", band="868", apply=True)
    assert not res.ok and not any("[warning]" in d for d in res.details), res.details


@pytest.mark.parametrize("target, band, other", [("daemon", "433", "868"),
                                                 ("meshtastic", "868", "433")])
def test_a_successful_applied_start_beside_the_other_side_is_warned(tmp_path, monkeypatch, target,
                                                                    band, other):
    """Once the new side came up beside the other one (a VERIFIED applied start), the result
    carries the shared-SPI warning, in either direction."""
    from lhpc.core.outcomes import CompResult, Outcome
    from lhpc.core.service_lifecycle_ops import SPI_SHARED_WARNING
    svc = _msvc(tmp_path, other) if target == "daemon" else _dsvc(tmp_path, other)
    if target == "meshtastic":
        assert svc.save_config_bundle(
            "meshtastic", values={"node_name": "Field Node", "node_short": "FN1"}).ok
    # Stubbed collaborator, and why: the launch itself (a real daemon or meshtasticd cannot run
    # here). The start's guards, preparation and FINALIZE are the real ones; finalize decides the
    # warning from the verified rows. The stand-in fills the ledger the coordinator hands it, as
    # the real launch does.
    def launched(self, prep, run):
        run.results.extend(CompResult(component=c.id, stack=s.id, action="start",
                                      outcome=Outcome.VERIFIED) for s, c in prep.order)
        return run
    monkeypatch.setattr(ControllerService, "_execute_start", launched)
    res = svc.start(target, band=band, apply=True)
    assert res.ok, res.summary
    assert f"  [warning] {SPI_SHARED_WARNING}" in res.details, res.details
    # the console's start banner shows the summary and these notes (`_stack-start`)
    assert SPI_SHARED_WARNING in svc.start_notes(res)


def test_a_restart_keeps_the_shared_spi_warning_for_the_console(tmp_path):
    """A restart's result is rebuilt from its stop and start legs (`_restore_optional`); the
    start leg's shared-SPI warning stays in it, so the console's restart banner shows it too."""
    from lhpc.core.service_lifecycle_ops import SPI_SHARED_WARNING
    svc = _dsvc(tmp_path, "433")
    started = ActionResult(True, "Run applied for 'meshtastic'.",
                           data={"spi_warning": SPI_SHARED_WARNING})
    # the private IS the seam under test: what a restart returns from its two legs
    res = svc._restore_optional("meshtastic", "868", ActionResult(True, "stopped"), started, [])
    assert SPI_SHARED_WARNING in svc.start_notes(res)




def _start_meshtastic_with(tmp_path, monkeypatch, states, *, source="auto", feed=None):
    """`lhpc stack start meshtastic@r1` (GPS feed in the plan, `source` the [gps] source) with the
    named components' run states stubbed and the feed's marker reading `feed`; returns (result by
    component, the result, the commands it ran)."""
    import dataclasses

    from lhpc.core import gps, service_lifecycle_ops
    from lhpc.core.config import save_gps
    from lhpc.core.model import RunState
    fake = FakeSystem(effective_group_names=frozenset({"spi", "gpio"}),
                      configured_group_names=frozenset({"spi", "gpio"}),
                      paths={"/usr/include/yaml-cpp/yaml.h", "/usr/include/jsoncpp/json/json.h", "/dev/spidev0.0",
                             str(tmp_path / "build/tools/meshtastic-cli/.venv/bin/meshtastic")})
    (tmp_path / "src" / "meshtastic-firmware").mkdir(parents=True)
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    assert svc.bootstrap(apply=True).ok
    assert svc.save_config_bundle("meshtastic", values={"node_name": "Field Node",
                                                        "node_short": "FN1"}).ok
    assert svc.save_stack_config("meshtastic", {"use_gps": "on"}, band="868").ok
    # Stubs the collaborator, the gpsd socket probe: a gpsd listens on this box (with `auto`, the
    # feed is planned only then), whether or not it delivers a position.
    monkeypatch.setattr(gps, "local_gpsd_listening", lambda *a, **k: True)
    save_gps(svc._paths, source=source)                         # the feed is in the start plan
    svc._invalidate_config()
    real = ControllerService.build_snapshot

    def snapshot(self, fresh=False):
        snap = real(self, fresh=fresh)
        for ss in snap.stacks:
            for cid, st in states.items():
                if cid in ss.components:
                    cs = ss.components[cid]
                    ss.components[cid] = dataclasses.replace(
                        cs, run_state=st, endpoints=tuple(
                            dataclasses.replace(e, present=(st == RunState.RUNNING))
                            for e in (cs.endpoints or ())))
        return snap
    # Stubs the collaborators: the status prober (the components read the given states), the
    # feed's own readiness marker, and the clock the feed gate polls with.
    monkeypatch.setattr(ControllerService, "build_snapshot", snapshot)
    from lhpc.core import instances                 # K5: the instance runs by the given states (no process table here)
    monkeypatch.setattr(instances, "instance_runs",
                        lambda svc, comp, inst, band: states.get(comp.id) in (RunState.RUNNING, RunState.DEGRADED))
    monkeypatch.setattr(instances, "endpoint_statuses", lambda svc, cs, inst: list(cs.endpoints or ()))   # as stubbed
    monkeypatch.setattr(ControllerService, "gps_feed_state", lambda self, comp, inst=None: dict(feed or {}))
    monkeypatch.setattr(service_lifecycle_ops.time, "sleep", lambda s: None)
    fake.calls.clear()
    res = svc.start("meshtastic", apply=True)
    return {r.component: r for r in res.results}, res, fake.calls


def test_a_running_stack_whose_auto_feed_has_no_source_starts_idempotently(tmp_path, monkeypatch):
    """`lhpc stack start meshtastic@r1` on a running meshtastic whose GPS feed is DEGRADED because
    its `auto` source delivers no position (source-lost) is already running, as a fresh start
    would admit it: nothing is launched, and it says so."""
    from lhpc.core.model import RunState
    by, res, calls = _start_meshtastic_with(tmp_path, monkeypatch, {
        "meshtastic-gps": RunState.DEGRADED, "meshtastic": RunState.RUNNING},
        source="auto", feed={"state": "source-lost", "detail": "no gpsd"})
    assert res.ok, res.summary
    assert by["meshtastic-gps"].outcome.value == "already_healthy"
    assert "WITHOUT position" in by["meshtastic-gps"].summary
    assert by["meshtastic"].outcome.value == "already_healthy"
    assert not any("meshtasticd" in " ".join(c) for c in calls)            # nothing launched



def test_a_running_meshtastic_started_through_the_run_warns_while_config_txt_waits_for_a_reboot(tmp_path, monkeypatch):
    """Live row E3 (`lhpc stack start meshtastic@r1 --yes`, the Pi 5): with the feed DEGRADED the start is not the
    already-healthy no-op but a run ("Run applied") that keeps meshtastic as it is; with config.txt edited to
    the other chip-select mode and no reboot, that run names meshtastic's refused next start too."""
    from lhpc.core import spi_mode
    from lhpc.core.model import RunState
    monkeypatch.setattr(spi_mode, "read_config_txt", lambda paths=None: "dtparam=spi=on\ndtoverlay=spi0-0cs\n")
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "kernel")
    by, res, _calls = _start_meshtastic_with(tmp_path, monkeypatch, {
        "meshtastic-gps": RunState.DEGRADED, "meshtastic": RunState.RUNNING},
        source="auto", feed={"state": "source-lost", "detail": "no gpsd"})
    assert res.ok and res.summary == "Run applied for 'meshtastic'.", res.summary
    assert by["meshtastic"].outcome.value == "already_healthy"
    assert [d for d in res.details if "[warning]" in d] == [
        "  [warning] meshtastic: running, but its next start is refused: reboot required: config.txt asks for soft "
        "SPI chip selects, but the running kernel booted with kernel"]

def test_an_explicit_gpsd_feed_without_its_source_still_blocks_the_start(tmp_path, monkeypatch):
    """Control: with an EXPLICIT gpsd source, a feed whose gpsd is gone is refused, as a fresh
    start refuses it."""
    from lhpc.core.model import RunState
    by, res, _calls = _start_meshtastic_with(tmp_path, monkeypatch, {
        "meshtastic-gps": RunState.DEGRADED, "meshtastic": RunState.RUNNING},
        source="gpsd", feed={"state": "source-lost", "detail": "no gpsd"})
    assert not res.ok, by
    assert by["meshtastic-gps"].outcome.value == "blocked"


def test_a_degraded_main_component_still_blocks_the_start(tmp_path, monkeypatch):
    """Control: a DEGRADED component the stack cannot do without stays a blocked start."""
    from lhpc.core.model import RunState
    by, res, _calls = _start_meshtastic_with(tmp_path, monkeypatch, {
        "meshtastic-gps": RunState.RUNNING, "meshtastic": RunState.DEGRADED},
        feed={"state": "ready", "sentences": 3})
    assert not res.ok
    assert by["meshtastic"].outcome.value == "blocked" and "DEGRADED" in by["meshtastic"].summary
