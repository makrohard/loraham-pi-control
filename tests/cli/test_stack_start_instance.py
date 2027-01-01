"""Item 7c2a (DEC-W15/W16/W31, K4ac): `lhpc stack start <stack>@<rid>` starts a copy on its radio's band, and a band
caller runs on the first enabled radio of its band; the band's further radios are the copies (the hardware list's).

An instance is told apart by its process spec's instance token (kiss-tnc: `--data-socket` = its radio's socket) and
by its ownership records' rid, the matcher kill.py uses. The CLI runs on a FakeSystem service over a temporary
runtime root: the daemon's CONF socket answers READY, the launch is recorded (Lifecycle.start), and a component's
readiness port is a declared listener."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from radios_fixture import R1, R2, R2_868, R3
from radios_fixture import kiss_on as _kiss_on

from lhpc.adapters.cli import main as cli
from lhpc.core import commands, daemon_control, radio_start
from lhpc.core.lifecycle import Lifecycle


def test_a_listed_instance_starts_on_its_radio_as_its_slot(box):
    rc, out, launches = box((R1, R2_868, R3), ports=(8267,))("start", "kiss@r3")
    assert ("loraham-kiss-tnc", "868", "r3") in launches, (launches, out)
    assert rc == 0, out


def test_an_instance_that_runs_is_already_healthy_and_nothing_launches(box, tmp_path):
    run = box((R1, R2_868, R3), procs={4100: _kiss_on("r3", tmp_path)}, ports=(8267,))
    rc, out, launches = run("start", "kiss@r3")
    assert rc == 0 and "already healthy" in out and launches == [], (out, launches)


def test_kiss_at_r1_is_not_healthy_because_kiss_at_r3_runs(box, tmp_path):
    # Only kiss@r3 runs; kiss@r1 is on r1 (433) and launches, never reads r3's process as its own.
    run = box((R1, R2_868, R3), procs={4100: _kiss_on("r3", tmp_path)}, ports=(8001,))
    rc, out, launches = run("start", "kiss@r1")                     # K3: named on its radio
    assert ("loraham-kiss-tnc", "433", "r1") in launches, (launches, out)


def test_kiss_at_r1_that_runs_beside_kiss_at_r3_is_already_healthy(box, tmp_path):
    # kiss@r1 runs while kiss@r3 is listed: its start is the no-op, judged on its own copy from copy_of, never a
    # re-derived radio.
    run = box((R1, R2_868, R3), procs={4100: _kiss_on("r1", tmp_path)}, ports=(8001,))
    rc, out, launches = run("start", "kiss@r1")                     # K3: named on its radio
    assert rc == 0 and "already healthy" in out and launches == [], (out, launches)


@pytest.mark.parametrize("target, port, band, warned", [
    ("kiss@r3", 8267, "868", False), ("kiss@r1", 8001, "433", True)])
def test_a_client_start_names_its_running_daemon_waiting_for_a_reboot_on_an_spi_radio_only(box, monkeypatch, target,
                                                                                          port, band, warned):
    # r3 is a USB stick: its daemon is no SPI bus user, so a chip-select change does not touch its next start
    from lhpc.core import spi_mode
    monkeypatch.setattr(spi_mode, "read_config_txt", lambda paths=None: "dtparam=spi=on\ndtoverlay=spi0-0cs\n")
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "kernel")
    rc, out, launches = box((R1, R2_868, R3), ports=(port,))("start", target)
    lines = out.splitlines()
    assert (rc, [c for c, _b, r in launches]) == (0, ["loraham-kiss-tnc"]), out
    assert "OK    Run applied for 'kiss'." in lines and f"  [ok] daemon already serving {band}" in lines, out   # anchor
    assert [ln for ln in lines if "[warning]" in ln] == [
        "  [warning] loraham-daemon: running, but its next start is refused: reboot required: config.txt asks for "
        "soft SPI chip selects, but the running kernel booted with kernel"] * warned, out


_DIY433 = R1.__class__("r1", "diy", "ch341-rfm98pw-433", "433", usb_serial="DIY43301")     # a USB radio on 433


@pytest.mark.parametrize("rows, warned", [((_DIY433, R3), False), ((R1, R3), True)], ids=["usb-only", "spi-listed"])
def test_a_daemon_start_without_a_radio_names_the_running_daemon_waiting_for_a_reboot_only_while_an_spi_radio_is_listed(
        box, monkeypatch, rows, warned):
    # `daemon` names no radio: its run order judges the spi.bus.0 claim on the list; a USB-only box has no SPI bus user
    from lhpc.core import spi_mode
    monkeypatch.setattr(spi_mode, "read_config_txt", lambda paths=None: "dtparam=spi=on\ndtoverlay=spi0-0cs\n")
    monkeypatch.setattr(spi_mode, "live_mode", lambda dt=None: "kernel")
    box(rows)
    res = cli.ControllerService().start("daemon", apply=True)
    assert (res.ok, res.summary) == (True, "'daemon' already healthy — nothing to start."), res.details
    assert "  [already_healthy] loraham-daemon: already running" in res.details, res.details              # anchor
    assert [ln for ln in res.details if "[warning]" in ln] == [
        "  [warning] loraham-daemon: running, but its next start is refused: reboot required: config.txt asks for "
        "soft SPI chip selects, but the running kernel booted with kernel"] * warned, res.details


def test_a_band_caller_takes_the_bands_first_radio(box):
    # K4b (no slots): a band caller (until K6) means the band's first enabled radio, r1; r2 is kiss@r2, an instance
    # like any other, so there is no choice to name.
    box((R1, R2, R3))
    svc = cli.ControllerService()
    comp = next(c for c in svc.stack("kiss").components if c.id == "loraham-kiss-tnc")
    inst, why = radio_start.client_instance(svc, comp, "433", None)
    assert (inst.rid, why) == ("r1", "")


def test_the_cli_refuses_an_instance_on_no_radio_of_the_list(box, capsys):
    box((R1, R2_868, R3))
    rc = cli.main(["stack", "start", "kiss@r9", "--yes"])
    err = capsys.readouterr().err
    assert rc == 1 and "kiss@r9: r9 " in err and "hardware list" in err


def test_poststart_takes_an_instance_like_every_stack_verb(box, capsys):
    # K4b: every instance is a stack's instance, so `poststart kiss@r3` reaches the stack's own answer (kiss declares
    # no post-start steps), no longer a "not for a copy" refusal.
    box((R1, R2_868, R3))
    rc = cli.main(["stack", "poststart", "kiss@r3", "--yes"])
    assert rc == 1 and "'kiss' declares no post-start steps." in capsys.readouterr().out


def test_the_plan_names_the_instance(box):
    rc, out, _launches = box((R1, R2_868, R3), ports=(8267,))("start", "kiss@r3")
    assert "Run plan for 'kiss@r3': 2 component(s) in order." in out, out


def test_an_instances_claims_are_its_own_and_the_template_keeps_its_keys(box):
    # Item 7a: the start's conflict check keys the target's claims by its instance (r3: BASE + 266, the kiss-serial
    # key with its radio's suffix); the template's keys are the manifest's, unchanged.
    from lhpc.core import instances
    box((R1, R2_868, R3))
    stack = cli.ControllerService().stack("kiss")
    claims = [r for c in stack.components for r in c.resources if not r.key.startswith("loraham.")]
    assert [instances.claim_key(r, commands.Instance("r3")) for r in claims] == ["tcp.port.8267",
                                                                                    "serial.loraham-kiss-r3"]
    assert [instances.claim_key(r, commands.TEMPLATE) for r in claims] == ["tcp.port.8001", "serial.loraham-kiss"]


def test_a_start_writes_no_per_stack_band_marker(box, tmp_path):
    # K4b (design 13.12.5): an instance's band is its radio's, so neither kiss@r1 (433's first radio, as a band
    # caller's start resolves) nor kiss@r3 writes state/running/kiss.band.
    run = box((R1, R2_868, R3), ports=(8001, 8267))
    assert run("start", "kiss@r1")[0] == 0 and run("start", "kiss@r3")[0] == 0
    assert not (tmp_path / "state" / "running" / "kiss.band").exists()


def test_an_instance_on_another_band_starts_while_kiss_at_r1_runs(box, tmp_path):
    # K4b: kiss@r1 running on 433 holds back no other instance: a band caller on 868 plans 868's first radio's
    # instance (kiss@r2), and kiss@r3 starts on its own radio.
    run = box((R1, R2_868, R3), procs={4100: _kiss_on("r1", tmp_path)}, ports=(8001, 8267))
    svc = cli.ControllerService()
    plan = svc.start("kiss", apply=False, band="868")
    assert plan.ok and plan.summary == "Run plan for 'kiss@r2': 2 component(s) in order.", plan.summary
    rc, out, launches = run("start", "kiss@r3")
    assert ("loraham-kiss-tnc", "868", "r3") in launches, (launches, out)


def test_a_running_copy_the_start_pass_reaches_is_judged_at_its_own_port(box, monkeypatch, tmp_path):
    # K4ac: when the start pass runs (here: the no-op check says no, as when another component of the order still
    # needs starting), a running kiss@r3 is judged by its own listener (8267), never kiss@r1's 8001: it is "already
    # running", not "foreign or half-started", and nothing launches it twice.
    from lhpc.core import instances
    monkeypatch.setattr(instances, "already_healthy", lambda *a, **k: False)
    run = box((R1, R2_868, R3), procs={4100: _kiss_on("r3", tmp_path)}, ports=(8267,))
    rc, out, launches = run("start", "kiss@r3")
    assert "running but not ready" not in out and "already running" in out, out
    assert rc == 0 and not [x for x in launches if x[0] == "loraham-kiss-tnc"], (launches, out)


# ---- 13.5 (CLEANUP-DESIGN-v13): graywolf is the only stack without its own radio ---------------------------------

def _graywolf_box(box, monkeypatch, procs=None, ports=(8134, 8213)):
    """The default list's shape (r1 433, r2 868) with a callsign set. Records every launch (component, params,
    instance), every Lifecycle.stop, and graywolf's required post-start launcher as the real renderer builds it from
    the params and instance the start hands it. The provisioning itself does not run (the stub reports success): this
    covers what the start hands it, not its execution."""
    from lhpc.core.jobs import JobResult, JobState
    from lhpc.core.lifecycle import Lifecycle
    run = box((R1, R2_868), procs=procs, ports=ports)
    assert cli.ControllerService().set_operator_identity(callsign="DL1ABC").ok
    seen, fake = {"launch": [], "stop": [], "post": []}, Lifecycle.start

    def start(self, stack, comp, params=None, band="", **kw):
        seen["launch"].append((comp, params, kw.get("inst")))
        return fake(self, stack, comp, params, band, **kw)

    def stop(self, comp, band=None, **kw):
        seen["stop"].append((comp.id, kw.get("rid")))
        from lhpc.core.outcomes import CompResult, Outcome
        return CompResult(component=comp.id, action="stop", outcome=Outcome.ALREADY_STOPPED, summary="")

    def post(self, stack, comp, comp_cfg, band="", inst=None, **kw):
        seen["post"].append(commands.render_post_launcher(
            comp.post_steps, comp, comp_cfg, self.config.operator, str(self.paths.runtime_root),
            str(self.source_dir(comp)), band, inst=inst, gps=self._gps_post_values(stack.id, inst), daemon=kw.get("daemon")))
        return JobResult(name=f"post-{comp.id}", state=JobState.SUCCEEDED, returncode=0, log_path="")
    monkeypatch.setattr(Lifecycle, "start", start)
    monkeypatch.setattr(Lifecycle, "stop", stop)
    monkeypatch.setattr(Lifecycle, "run_required_post_start", post)
    return run, seen


@pytest.mark.parametrize("saved, want", [(None, "8134"), ("9000", "9133")])
def test_graywolf_at_r2_runs_on_kiss_at_r2_and_r2s_daemon(box, monkeypatch, saved, want):
    # 13.5: the cross-stack dependency takes the dependent's radio (r2's daemon, kiss@r2, then graywolf@r2); graywolf's
    # provisioning is handed the port kiss@r2 is launched with (K6S-2: its saved base, else 8001, + 133) and its web UI
    # is r2's (8080 + 133)
    # kiss's readiness endpoint and the serial bridge stay at {port:8001} whatever kiss_port is saved (manifest,
    # pre-existing since 0.13: reported); the box declares that listener too, so the start verifies.
    run, seen = _graywolf_box(box, monkeypatch, ports=(int(want), 8134, 8213))
    if saved:
        assert cli.ControllerService().save_config_bundle("kiss", values={"kiss_port": saved},
                                                          inst=commands.Instance("r2", band="868")).ok
    rc, out, launches = run("start", "graywolf@r2")
    assert rc == 0, out
    assert launches == [("loraham-daemon", "868", "r2"), ("loraham-kiss-tnc", "868", "r2"),
                        ("graywolf", "868", "r2")], (launches, out)
    op = cli.ControllerService().config().operator
    kcomp, kparams, kinst = next(x for x in seen["launch"] if x[0].id == "loraham-kiss-tnc")
    kargv = commands.expand_argv(kcomp.run_argv, kcomp, kparams, op, "/rt", "/src", "868", inst=kinst)
    assert kargv[kargv.index("--kiss-port") + 1] == want                                 # kiss@r2's launched port
    (script,) = seen["post"]
    assert f"'--tnc-host', '127.0.0.1', '--tnc-port', '{want}'" in script, script[:800]
    comp, params, inst = next(x for x in seen["launch"] if x[0].id == "graywolf")
    assert "127.0.0.1:8213" in commands.expand_argv(comp.run_argv, comp, params, op, "/rt", "/src", "868", inst=inst)


def test_graywolf_at_r2_leaves_a_running_kiss_at_r1_alone(box, monkeypatch, tmp_path):
    run, seen = _graywolf_box(box, monkeypatch, procs={4100: _kiss_on("r1", tmp_path)})
    rc, out, launches = run("start", "graywolf@r2")
    assert rc == 0, out
    assert [x for x in launches if x[0] == "loraham-kiss-tnc"] == [("loraham-kiss-tnc", "868", "r2")], (launches, out)
    assert [s for s in seen["stop"] if s[0] == "loraham-kiss-tnc"] == [], seen["stop"]     # never stopped nor replaced
    assert cli.ControllerService()._system.procfs.cmdlines()[4100] == _kiss_on("r1", tmp_path)       # its process untouched


def _meshtastic_at_r2(box, tmp_path, monkeypatch):
    """`lhpc stack start meshtastic@r2` on a runtime where r2's daemon never ran (no logs/r2), RF log on (the default)."""
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.paths import Paths
    run = box((R3, R2_868))
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp, *a, **k: [])
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"node_name": "TEST", "node_short": "T"},
                               inst=Instance("r2"))
    assert not (tmp_path / "logs" / "r2").exists()
    return run


def test_a_meshtastic_start_on_a_radio_whose_daemon_never_ran_has_its_trace_directory(box, tmp_path, monkeypatch):
    """meshtasticd opens Logging.TraceFile at start and crashed ("traceFile open failure", "free(): invalid pointer")
    when logs/<rid>/ was missing; the config names that directory only once it exists."""
    rc, out, launches = _meshtastic_at_r2(box, tmp_path, monkeypatch)("start", "meshtastic@r2")
    text = (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").read_text()
    assert f"TraceFile: {tmp_path}/logs/r2/rf-meshtastic.log" in text, out
    d = tmp_path / "logs" / "r2"
    assert d.is_dir() and not d.is_symlink(), out
    assert any(c == "meshtastic" and rid == "r2" for c, _band, rid in launches), (launches, out)


def test_a_meshtastic_start_whose_trace_directory_is_a_file_launches_nothing(box, tmp_path, monkeypatch):
    run = _meshtastic_at_r2(box, tmp_path, monkeypatch)
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / "r2").write_text("not a directory")
    rc, out, launches = run("start", "meshtastic@r2")
    assert rc != 0 and "logs/r2" in out, out
    assert not (tmp_path / "config" / "files" / "r2" / "meshtasticd.yaml").exists()
    assert not [c for c, _band, rid in launches if rid == "r2"], launches     # nothing of meshtastic@r2 launched


# ---- Meshtastic's backend at its start (plan MT v6 §3.3): the first start of an unsaved instance decides it --------

CAPABLE, OLDER = b"\x7fELF meshtasticd ... TransparentDevice ...", b"\x7fELF meshtasticd ... RF95 ..."
PORTS = (24513, 4536, 9576, 24646, 4669, 9709)       # r2's and r3's bridge, API and web ports (base + 133 x (n - 1))
REFUSED = ("backend daemon needs a meshtasticd build with transparent radio (the binary, the pinned build or the dev lane); "
           "use backend spi on an SPI radio or switch Meshtastic to the binary (lhpc update meshtastic --source binary --yes)")


def _meshtastic_box(box, tmp_path, monkeypatch, binary=None, procs=None):
    """Box (r3 a USB Meshtastic stick on 868, r2 the LoRaHAM SPI board's 868), meshtastic named on both radios;
    `binary`: the bytes of the built meshtasticd (None: not built); `procs`: what runs. r2's daemon answers READY once
    launched or running (the start SETs Meshtastic's TXMODE and LBT rows on it, plan MT v6 §3.5)."""
    import radios_fixture
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    replies, r2_ready = dict(radios_fixture.INSTANCE_READY), {
        "/fake/state/loraham/loraconf-r2.sock": b"STATUS RADIO=READY ID=r2 BOUND=- TXMODE=MANAGED\n"}
    if any(argv[-2:] == ["--id", "r2"] for argv in (procs or {}).values()):
        replies.update(r2_ready)                                         # r2's daemon runs already
    monkeypatch.setattr(radios_fixture, "INSTANCE_READY", replies)       # this test's copy: the box's reply table
    run = box((R3, R2_868), procs=procs, ports=PORTS)
    launch = Lifecycle.start

    def start(self, stack, comp, *a, **kw):
        if comp.id == "loraham-daemon" and (kw.get("inst") or commands.TEMPLATE).rid == "r2":
            replies.update(r2_ready)
        return launch(self, stack, comp, *a, **kw)
    monkeypatch.setattr(Lifecycle, "start", start)
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, comp, *a, **k: [])
    monkeypatch.setattr(ControllerService, "_run_post_start", lambda self, *a, **k: (None, ""))   # region: no CLI here
    for rid in ("r2", "r3"):
        cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"node_name": "TEST", "node_short": "T"},
                                   inst=Instance(rid))
    if binary is not None:
        exe = tmp_path / "build" / "tools" / "meshtasticd" / "meshtasticd"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(binary)
    return run


def _saved_backend(tmp_path, rid):
    """The `backend` meshtastic@<rid>'s settings file saves (read here, not with the code under test), None: none."""
    import tomllib
    f = tmp_path / "config" / "stacks" / f"meshtastic@{rid}.toml"
    return tomllib.loads(f.read_text()).get("backend") if f.exists() else None


def _mt(launches, rid):
    return [c for c, _band, r in launches if r == rid and c.startswith("meshtastic")]


def test_meshtastic_on_the_daemon_starts_with_txmode_and_the_lbt_rows_never_a_radio_row_or_power(
        box, tmp_path, monkeypatch):
    # plan MT v6 §3.5: the bridge sets the radio rows and POWER is its ceiling; the start sends TXMODE + the LBT rows
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    svc = cli.ControllerService()
    fake, path = svc._system.runner, "/fake/state/loraham/loraconf-r3.sock"         # the FakeSystem (its unix client: watched)
    fake.unix_replies[path] = b"STATUS RADIO=READY ID=r3 BOUND=- TXMODE=DIRECT\n"     # TXMODE needs its SET
    request = fake.request

    def daemon(p, payload, timeout, max_bytes):                  # the daemon takes the SET: its STATUS says so
        if payload == b"SET TXMODE=MANAGED\n":
            fake.unix_replies[p] = fake.unix_replies[p].replace(b"TXMODE=DIRECT", b"TXMODE=MANAGED")
        return request(p, payload, timeout, max_bytes)
    monkeypatch.setattr(fake, "request", daemon)
    assert svc.save_daemon_params("meshtastic", {"POWER": "12", "CADIDLE": "60"}, rid="r3").ok
    rc, out, _launches = run("start", "meshtastic@r3")
    sets = sorted(d.decode().strip() for p, d in fake.sent if d.startswith(b"SET "))
    assert (rc, {p for p, _d in fake.sent}, sets) == (0, {path}, sorted([
        "SET TXMODE=MANAGED", "SET TXQUEUE=1", "SET CADMONITOR=0", "SET CADRSSI=-90", "SET CADWAIT=1000",
        "SET CADIDLE=60", "SET CADTXAFTERTIMEOUT=1"])), out


def test_meshtastic_on_a_usb_radio_starts_through_the_daemon_and_its_bridge(box, tmp_path, monkeypatch):
    # D2/D3: the default backend reaches any radio
    rc, out, launches = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)("start", "meshtastic@r3")
    assert (rc, _mt(launches, "r3")) == (0, ["meshtastic-bridge", "meshtastic"]), out
    assert _saved_backend(tmp_path, "r3") is None                 # its static default is the default: nothing saved


@pytest.mark.parametrize("op", ["start", "restart"])
def test_meshtastic_with_a_power_its_bridge_does_not_take_is_refused_and_the_value_stays(box, tmp_path, monkeypatch, op):
    """The bridge ends at once with a --max-power outside 1 to 17: a POWER the radio's row has for every stack, or one
    saved for Meshtastic by an older release."""
    import radios_fixture
    from lhpc.core import config as cfgmod
    from lhpc.core import instances
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    run, svc = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE), cli.ControllerService()
    stopped = _stops_end(monkeypatch, tmp_path, "r3")
    if op == "restart":                                           # it runs, with the POWER from before
        radios_fixture.launch_record(tmp_path, "meshtastic", "meshtastic", "r3", "868", radios_fixture.NO_PID + 1)
        radios_fixture.live_records(monkeypatch, [radios_fixture.NO_PID + 1])
    assert svc.save_daemon_params("daemon", {"POWER": "18"}, rid="r3").ok
    rc, out, launches = run(op, "meshtastic@r3")
    assert rc == 1 and "r3's POWER 18 dBm is outside Meshtastic's 1–17 dBm" in out and launches == [], (out, launches)
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"dp_POWER": "0"}, inst=Instance("r3"))
    svc = cli.ControllerService()
    res = getattr(svc, op)("meshtastic", apply=True, inst=instances.copy_of(svc, "meshtastic", "r3")[0])      # no plan first
    assert not res.ok and "r3's POWER 0 dBm is outside Meshtastic's 1–17 dBm" in res.summary, res.summary
    assert stopped == []                                          # what runs keeps running
    assert cli.ControllerService()._daemon_param_applies("meshtastic", "r3")["POWER"] == "0"
    assert cli.ControllerService().save_daemon_params("meshtastic", {"POWER": "17"}, rid="r3").ok
    rc, out, launches = run(op, "meshtastic@r3")
    assert (rc, _mt(launches, "r3")) == (0, ["meshtastic-bridge", "meshtastic"]), out


def test_the_bridge_alone_is_refused_with_a_power_it_does_not_take(box, tmp_path, monkeypatch):
    """`lhpc start meshtastic-bridge@r3`: the component's start hands the same POWER to the bridge as the stack's."""
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    _stops_end(monkeypatch, tmp_path, "r3")
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"dp_POWER": "18"}, inst=Instance("r3"))
    rc, out, launches = run("start", "meshtastic-bridge@r3")
    assert rc == 1 and "r3's POWER 18 dBm is outside Meshtastic's 1–17 dBm" in out and launches == [], (out, launches)
    assert cli.ControllerService().save_daemon_params("meshtastic", {"POWER": "17"}, rid="r3").ok
    rc, out, launches = run("start", "meshtastic-bridge@r3")
    assert (rc, _mt(launches, "r3")) == (0, ["meshtastic-bridge"]), out


@pytest.mark.parametrize("op", ["start", "restart"])
def test_meshtastic_on_spi_starts_with_the_radios_power_20(box, tmp_path, monkeypatch, op):
    """The limit is the bridge's: on spi no bridge runs, and a radio with the +20 dBm grant and POWER 20 starts."""
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    run, svc = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE), cli.ControllerService()
    _stops_end(monkeypatch, tmp_path, "r2")
    assert svc.set_high_power("r2", "on").ok and svc.save_daemon_params("daemon", {"POWER": "20"}, rid="r2").ok
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"backend": "spi"}, inst=Instance("r2"))
    assert radio_start.post_power(cli.ControllerService(), "meshtastic", "r2") == "20"
    rc, out, launches = run(op, "meshtastic@r2")
    assert (rc, _mt(launches, "r2")) == (0, ["meshtastic"]), out


@pytest.mark.parametrize("binary", [OLDER, None], ids=["older-build", "not-built"])
def test_meshtastic_on_a_usb_radio_without_a_transparent_build_is_refused_with_the_one_line(
        box, tmp_path, monkeypatch, binary):
    # D4: offered and installable on any radio, only its start is refused
    from lhpc.core import instances
    run = _meshtastic_box(box, tmp_path, monkeypatch, binary)
    assert "r3" in instances.eligible(cli.ControllerService().stack("meshtastic"), cli.ControllerService())
    rc, out, launches = run("start", "meshtastic@r3")
    assert rc == 1 and f"meshtastic@r3: {REFUSED}" in out and launches == [], (out, launches)


def test_the_first_start_of_an_unsaved_spi_radio_saves_daemon_on_a_transparent_build(box, tmp_path, monkeypatch):
    # D3 ("daemon where the build supports transparent")
    rc, out, launches = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)("start", "meshtastic@r2")
    assert (rc, _saved_backend(tmp_path, "r2")) == (0, "daemon"), out
    assert [c for c, _b, r in launches if r == "r2"] == ["loraham-daemon", "meshtastic-bridge", "meshtastic"], launches


def test_the_first_start_of_an_unsaved_spi_radio_on_an_older_build_runs_spi_and_saves_nothing(
        box, tmp_path, monkeypatch):
    # D4 (an SPI radio with an older meshtasticd keeps running on spi): the 0.14.4 start, nothing decided early
    rc, out, launches = _meshtastic_box(box, tmp_path, monkeypatch, OLDER)("start", "meshtastic@r2")
    assert (rc, _mt(launches, "r2"), _saved_backend(tmp_path, "r2")) == (0, ["meshtastic"], None), out


def test_a_saved_backend_wins_over_the_build(box, tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    cfgmod.update_stack_config(Paths(runtime_root=tmp_path), "meshtastic", {"backend": "spi"}, inst=Instance("r2"))
    rc, out, launches = run("start", "meshtastic@r2")
    assert (rc, _mt(launches, "r2"), _saved_backend(tmp_path, "r2")) == (0, ["meshtastic"], "spi"), out


def test_the_first_start_beside_the_radios_running_daemon_is_planned_and_run_as_its_client(box, tmp_path, monkeypatch):
    # F1/F7: decided BEFORE the claims are read, so the daemon serving r2 is no conflict of the static spi claims;
    # the plan shows the apply's backend and writes nothing
    from lhpc.core import instances
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE,
                          procs={4200: ["loraham_daemon", "--radio", "868", "--id", "r2"]})
    svc = cli.ControllerService()
    comp = svc.stack("meshtastic").component("meshtastic")
    assert instances.backend_of(svc, "meshtastic", comp, "r2") == "spi"           # unsaved: the static default
    plan = svc.start("meshtastic", inst=instances.copy_of(svc, "meshtastic", "r2")[0])
    assert plan.ok and "  [start] meshtastic-bridge (band 868)" in plan.details, (plan.summary, plan.details)
    assert _saved_backend(tmp_path, "r2") is None                                  # the plan wrote nothing
    rc, out, launches = run("start", "meshtastic@r2")
    assert (rc, _mt(launches, "r2"), _saved_backend(tmp_path, "r2")) == (0, ["meshtastic-bridge", "meshtastic"],
                                                                          "daemon"), out
    assert ("loraham-daemon", "868", "r2") not in launches                         # its running daemon serves it


def test_the_unanswered_start_of_an_unsaved_spi_radio_shows_its_daemon_plan_and_writes_nothing(
        box, tmp_path, monkeypatch, capsys):
    # what the hardware kit reads as the radio's backend (rf-proof.sh form mt_be): the start without --yes on a closed
    # stdin prints the plan the apply would run, answers no, and starts or saves nothing
    from lhpc.core.lifecycle import Lifecycle
    _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    started, real = [], Lifecycle.start
    monkeypatch.setattr(Lifecycle, "start", lambda self, stack, comp, *a, **kw: started.append(comp.id) or real(
        self, stack, comp, *a, **kw))
    rc = cli.main(["stack", "start", "meshtastic@r2"])
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert rc == 0 and "Aborted." in out and "OK    Run plan for 'meshtastic@r2': 3 component(s) in order." in lines, out
    assert {"  [start] meshtastic-bridge (band 868)", "  [start] meshtastic (band 868)"} <= set(lines), out
    assert (started, _saved_backend(tmp_path, "r2")) == ([], None)


def test_spi_chosen_after_the_first_start_is_kept_and_runs(box, tmp_path, monkeypatch):
    # A1e (an operator's backend choice persists): a saved `backend spi` stays, the next start runs meshtasticd alone
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    rc, out, _launches = run("start", "meshtastic@r2")
    assert (rc, _saved_backend(tmp_path, "r2")) == (0, "daemon"), out
    assert cli.main(["config", "meshtastic@r2", "backend", "spi"]) == 0
    assert _saved_backend(tmp_path, "r2") == "spi"
    del _launches[:]
    rc, out, launches = run("start", "meshtastic@r2")
    assert (rc, [c for c, _b, r in launches if r == "r2"], _saved_backend(tmp_path, "r2")) == (
        0, ["meshtastic"], "spi"), out


def test_spi_set_in_the_cli_before_the_first_start_is_kept_and_runs(box, tmp_path, monkeypatch):
    # A1g (an upgraded box's SPI radios are unsaved; "to keep SPI ... set it in the CLI"): the CLI's `backend spi` is
    # kept, so the first start on a transparent build runs meshtasticd alone; another key set at its default stays
    # unsaved (overrides-only)
    import tomllib
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    own = tmp_path / "config" / "stacks" / "meshtastic@r2.toml"
    assert cli.main(["config", "meshtastic@r2", "region", "EU_868"]) == 0
    assert cli.main(["config", "meshtastic@r2", "backend", "spi"]) == 0
    saved = tomllib.loads(own.read_text())
    assert (saved.get("backend"), "region" in saved) == ("spi", False), saved
    rc, out, launches = run("start", "meshtastic@r2")
    assert (rc, [c for c, _b, r in launches if r == "r2"], _saved_backend(tmp_path, "r2")) == (
        0, ["meshtastic"], "spi"), out


@pytest.mark.parametrize("build, keep, want", [(CAPABLE, False, "daemon"), (CAPABLE, True, "spi"), (OLDER, False, None)],
                         ids=["transparent-build", "spi-kept", "older-build"])
def test_the_settings_say_what_the_next_start_takes_while_no_backend_is_saved(
        box, tmp_path, monkeypatch, capsys, build, keep, want):
    """The value shown for an unsaved SPI radio is `spi`; the note beside it names the other backend its next start
    saves and the command that keeps `spi`. Nothing is noted where the start runs what is shown."""
    run = _meshtastic_box(box, tmp_path, monkeypatch, build)

    def shown():
        capsys.readouterr()
        assert cli.main(["config", "meshtastic@r2", "backend"]) == 0
        value = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("  value"))
        assert cli.main(["config", "meshtastic@r2"]) == 0
        listed = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    backend = "))
        assert ("next start takes daemon" in value) == ("next start takes daemon" in listed), (value, listed)
        return value.split()[2], "next start takes daemon" in value, value
    backend, noted, line = shown()
    assert (backend, noted) == ("spi", build == CAPABLE), line
    if keep:
        assert cli.main(line.rstrip(")").split("lhpc ")[1].split()) == 0             # the command as the note gives it
        assert shown()[:2] == ("spi", False)
    rc, out, _launches = run("start", "meshtastic@r2")
    assert (rc, _saved_backend(tmp_path, "r2")) == (0, want), out
    assert shown()[:2] == (want or "spi", False)


def test_spi_set_in_the_cli_on_an_older_build_is_kept_when_a_transparent_build_comes(box, tmp_path, monkeypatch):
    # A1g: the CLI's `backend spi` on an unsaved SPI radio is a choice on any build, so a later transparent build's
    # next start keeps running spi
    run = _meshtastic_box(box, tmp_path, monkeypatch, OLDER)
    rc, out, _launches = run("start", "meshtastic@r2")
    assert (rc, _saved_backend(tmp_path, "r2")) == (0, None), out
    assert cli.main(["config", "meshtastic@r2", "backend", "spi"]) == 0
    assert _saved_backend(tmp_path, "r2") == "spi"
    (tmp_path / "build" / "tools" / "meshtasticd" / "meshtasticd").write_bytes(CAPABLE)
    del _launches[:]
    rc, out, launches = run("start", "meshtastic@r2")
    assert (rc, _mt(launches, "r2"), _saved_backend(tmp_path, "r2")) == (0, ["meshtastic"], "spi"), out


def test_the_restart_plan_of_an_unsaved_spi_radio_shows_what_its_apply_runs_and_writes_nothing(
        box, tmp_path, monkeypatch):
    # §3.3: the restart's plan takes its start's first-start step
    from lhpc.core import instances
    _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    svc = cli.ControllerService()
    plan = svc.restart("meshtastic", inst=instances.copy_of(svc, "meshtastic", "r2")[0])
    assert plan.ok and plan.details == ["  [daemon] start/ensure --radio 868", "  [start] meshtastic-bridge (band 868)",
                                        "  [start] meshtastic (band 868)"], (plan.summary, plan.details)
    assert _saved_backend(tmp_path, "r2") is None                                  # the plan wrote nothing


def _stops_end(monkeypatch, tmp_path, rid):
    """Lifecycle.stop ends what `rid`'s instance runs: its records are gone, each component STOPPED. Returns the list of
    the components stopped so far."""
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.outcomes import CompResult, Outcome
    stopped = []

    def stop(self, comp, band=None, **kw):
        stopped.append(comp.id)
        for f in (tmp_path / "state" / "owned").glob(f"{comp.id}__*__{rid}.json"):
            f.unlink()
        return CompResult(component=comp.id, action="stop", outcome=Outcome.STOPPED, summary="stopped")
    monkeypatch.setattr(Lifecycle, "stop", stop)
    return stopped


def test_the_restart_of_an_unsaved_spi_radio_runs_its_plan_and_saves_daemon(box, tmp_path, monkeypatch):
    # §3.3: the restart takes its start's first-start step, the apply's save before the restart's guards
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    _stops_end(monkeypatch, tmp_path, "r2")
    rc, out, launches = run("restart", "meshtastic@r2")
    assert (rc, [c for c, _b, r in launches if r == "r2"], _saved_backend(tmp_path, "r2")) == (
        0, ["loraham-daemon", "meshtastic-bridge", "meshtastic"], "daemon"), out


def test_a_running_unsaved_spi_radio_restarts_on_spi_in_its_plan_and_its_apply(box, tmp_path, monkeypatch):
    # §3.3 + the backend save rule (a running instance's backend changes at its next start): plan and apply agree
    import radios_fixture
    from lhpc.core import instances
    pid = radios_fixture.NO_PID + 1
    run = _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    radios_fixture.launch_record(tmp_path, "meshtastic", "meshtastic", "r2", "868", pid)
    radios_fixture.live_records(monkeypatch, [pid])
    _stops_end(monkeypatch, tmp_path, "r2")
    svc = cli.ControllerService()
    assert instances.running_keys(svc, "meshtastic") == ["meshtastic@r2"]
    plan = svc.restart("meshtastic", inst=instances.copy_of(svc, "meshtastic", "r2")[0])
    assert plan.ok and [d for d in plan.details if d.split()[0] in ("[daemon]", "[start]")] == [
        "  [start] meshtastic (band 868)"], (plan.summary, plan.details)
    rc, out, launches = run("restart", "meshtastic@r2")
    assert (rc, [c for c, _b, r in launches if r == "r2"], _saved_backend(tmp_path, "r2")) == (
        0, ["meshtastic"], None), out


def _confirmed_web_job(box, tmp_path, monkeypatch, op, between=None):
    """r2's web `op` as the console runs it: the confirm page's plan_hash, `between()` (a change before the job), then
    `lhpc _stack-start --plan-hash` for a reserved, tracked attempt: (rc, launched component ids, the attempt's detail)."""
    import os

    from lhpc.core import instances, jobresult, jobs, procident
    from lhpc.core.lifecycle import Lifecycle
    _meshtastic_box(box, tmp_path, monkeypatch, CAPABLE)
    _stops_end(monkeypatch, tmp_path, "r2")
    launched, launch = [], Lifecycle.start
    monkeypatch.setattr(Lifecycle, "start", lambda self, stack, comp, *a, **kw: launched.append(comp.id) or launch(
        self, stack, comp, *a, **kw))
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("LHPC_WEBJOB_GATE_TIMEOUT_S", "0.3")
    svc = cli.ControllerService()
    inst = instances.copy_of(svc, "meshtastic", "r2")[0]
    plan = svc.run_action(op, "meshtastic", apply=False, inst=inst)
    shown = instances.plan_hash(svc, op, "meshtastic", inst, "", plan)          # what the confirm page carries
    if between:
        between()
    log, aid = f"web-{op}-meshtastic-r2.log", "b" * 32
    assert jobresult.reserve(svc._paths, log, aid, op, "meshtastic", "meshtastic", [])
    assert jobs.write_job_marker(svc._paths, log, os.getpid(), "meshtastic", op,
                                 ident=procident.proc_identity(os.getpid()), attempt_id=aid)
    rc = cli.main(["_stack-start", "meshtastic", "--web-result", log, "--attempt-id", aid, "--radio", "r2",
                   "--plan-hash", shown, *(["--restart"] if op == "restart" else [])])
    return rc, launched, (jobresult.read_one(svc._paths, log) or {}).get("detail", "")


@pytest.mark.parametrize("op", ["start", "restart"])
def test_a_confirmed_web_job_of_an_unsaved_spi_radio_runs_across_its_first_start_save(box, tmp_path, monkeypatch, op):
    # §3.3 + W2: the confirm page hashes the config its job's first-start save makes, so the job runs what was confirmed
    rc, launched, detail = _confirmed_web_job(box, tmp_path, monkeypatch, op)
    assert (rc, launched, _saved_backend(tmp_path, "r2")) == (
        0, ["loraham-daemon", "meshtastic-bridge", "meshtastic"], "daemon"), detail


@pytest.mark.parametrize("op", ["start", "restart"])
def test_a_confirmed_web_job_whose_build_lost_transparent_radio_is_plan_changed_and_launches_nothing(
        box, tmp_path, monkeypatch, op):
    # W2: the page confirmed the first start's daemon plan; with an older build before the job the start runs spi
    exe = tmp_path / "build" / "tools" / "meshtasticd" / "meshtasticd"
    rc, launched, detail = _confirmed_web_job(box, tmp_path, monkeypatch, op, between=lambda: exe.write_bytes(OLDER))
    assert (rc != 0, launched, _saved_backend(tmp_path, "r2")) == (True, [], None), detail
    assert f"Cannot {op} 'meshtastic': the plan changed since it was confirmed" in detail, detail


@pytest.mark.parametrize("binary", [OLDER, None], ids=["older-build", "not-built"])
def test_the_restart_plan_on_a_build_without_transparent_radio_is_refused_with_the_starts_line(
        box, tmp_path, monkeypatch, binary):
    # §3.3: the restart's plan takes its start's first-start step, its refusal too
    from lhpc.core import instances
    _meshtastic_box(box, tmp_path, monkeypatch, binary)
    svc = cli.ControllerService()
    plan = svc.restart("meshtastic", inst=instances.copy_of(svc, "meshtastic", "r3")[0])
    assert (plan.ok, plan.summary) == (False, f"Refusing to restart: meshtastic@r3: {REFUSED}"), (plan.summary, plan.details)


@pytest.mark.parametrize("on_868", [(R3,), (R2_868, R3)], ids=["one-radio", "two-radios"])
@pytest.mark.parametrize("op, step", [("start", "start"), ("restart", "stop"), ("stop", "stop")])
def test_a_live_set_is_refused_while_a_stack_starts_or_stops_on_that_radio(box, monkeypatch, tmp_path, on_868, op, step):
    # From a second terminal, in the middle of the launch or of the stop. The band's other radio is free meanwhile. One radio on
    # the band is the control: its key and the band's are the same.
    run = box((R1, *on_868), procs={} if op == "start" else {4100: _kiss_on("r3", tmp_path)}, ports=(8267,))
    svc = cli.ControllerService()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    real, said = getattr(Lifecycle, step), {}

    def going_on(self, *a, **k):
        if not said:
            with ThreadPoolExecutor(1) as other:
                said.update({r.id: other.submit(svc.daemon_set, r.id, "CADWAIT", "700", apply=True).result().details[0] for r in on_868})
        return real(self, *a, **k)
    monkeypatch.setattr(Lifecycle, step, going_on)
    run(op, "kiss@r3")
    assert "radio r3 is busy" in said["r3"] and f"{op} on 'kiss" in said["r3"], said
    said["r3"] = svc.daemon_set("r3", "CADWAIT", "700", apply=True).details[0]                   # and r3 after it
    assert all("sent, but" in d for d in said.values()), said                         # this box's daemon does not echo it


@pytest.mark.parametrize("rows", [(R1, R3), (R1, R2_868, R3)], ids=["one-radio", "two-radios"])
@pytest.mark.parametrize("live, start", [("set", "kiss@r3"), ("apply", "daemon@r3")])
def test_a_start_is_refused_while_a_live_set_waits_for_the_daemon(box, monkeypatch, tmp_path, rows, live, start):
    # A SET of the daemon page or the terminal, and Apply live of the KISS that runs there. One radio on the band is the control.
    run = box(rows, procs={4100: _kiss_on("r3", tmp_path)} if live == "apply" else {}, ports=(8267,))
    svc = cli.ControllerService()
    monkeypatch.setattr(type(svc), "_SELF_LOCK_WAIT_S", 0.0)
    asked, meanwhile = [], []

    def answer(_system, rid, *_a):
        asked.append(rid)
        if len(asked) == 1:                                                  # a start that goes through sends its own
            with ThreadPoolExecutor(1) as other:
                meanwhile.append(other.submit(run, "start", start).result())
        return True, True, ""
    monkeypatch.setattr(daemon_control, "apply_set", answer)
    res = svc.daemon_set("r3", "CADWAIT", "700", apply=True) if live == "set" else svc.apply_daemon_params("kiss", rid="r3")
    assert meanwhile, res
    rc, out, launches = meanwhile[0]
    assert rc == 1 and "'claim.loraham.radio.r3' is busy: apply on" in out and launches == [], out
