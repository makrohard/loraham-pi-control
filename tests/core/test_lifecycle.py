"""Tests for the lifecycle layer: build/stop/logs jobs and the bounded TX test.

All fakes — no real processes, no hardware, no RF.
"""

from __future__ import annotations

import time

from lhpc.core.config import Config
from lhpc.core.jobs import run_job
from lhpc.core.lifecycle import Lifecycle
from lhpc.core.model import (
    Component,
    ComponentKind,
    ProcessSpec,
    Requirement,
)
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem


def _life(system, tmp_path) -> Lifecycle:
    return Lifecycle(Paths(runtime_root=tmp_path), (), Config(values={}), system)


def test_missing_requirement_detected_with_install_hint(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     requires=(Requirement(cmd="nope_xyz", install="sudo apt install nope"),))
    fake = FakeSystem(commands={
        ("/bin/sh", "-c", "command -v nope_xyz"): CommandResult(1, "", ""),
    })
    missing = _life(fake.system, tmp_path).missing_requirements(comp)
    assert len(missing) == 1 and missing[0].install == "sudo apt install nope"


def test_present_requirement_not_flagged(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     requires=(Requirement(cmd="sh"),))
    fake = FakeSystem(commands={
        ("/bin/sh", "-c", "command -v sh"): CommandResult(0, "/bin/sh\n", ""),
    })
    assert _life(fake.system, tmp_path).missing_requirements(comp) == []


def test_run_job_writes_log_and_reports_success(tmp_path):
    argv = ["echo", "hi"]
    fake = FakeSystem(commands={tuple(argv): CommandResult(0, "hi\n", "")})
    res = run_job(fake.system.runner, name="t", argv=argv, cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path))
    assert res.ok and res.tail == ["hi"]
    assert (tmp_path / "logs" / "t.log").read_text() == "hi\n"


def test_run_job_failure_state(tmp_path):
    argv = ["false"]
    fake = FakeSystem(commands={tuple(argv): CommandResult(1, "", "boom")})
    res = run_job(fake.system.runner, name="t", argv=argv, cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path))
    assert not res.ok and res.returncode == 1


def test_run_job_announces_log_path_at_creation(tmp_path):
    # on_log_open fires the MOMENT the log file exists (before the run) with the EXACT path the
    # job writes to — so a long, silent build can be tailed from another terminal.
    from pathlib import Path
    argv = ["echo", "hi"]
    fake = FakeSystem(commands={tuple(argv): CommandResult(0, "hi\n", "")})
    seen: list = []
    res = run_job(fake.system.runner, name="build-x", argv=argv, cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path),
                  on_log_open=lambda name, path: seen.append((name, path)))
    assert seen == [("build-x", str(tmp_path / "logs" / "build-x.log"))]
    assert seen[0][1] == res.log_path and Path(res.log_path).exists()   # announced == the file it wrote


def test_logs_resolves_newest_build_log_over_stale_unsuffixed(tmp_path, fake_clock):
    # `lhpc logs <comp>` (band-less) resolves to the NEWEST job log across start/build/test,
    # so it agrees with what a just-finished build wrote — never a stale unsuffixed sibling.
    import os
    comp = Component(id="widget", name="Widget", kind=ComponentKind.SERVICE)
    life = _life(FakeSystem().system, tmp_path)
    logs = life.logs_dir()
    logs.mkdir(parents=True, exist_ok=True)
    stale = logs / "build-widget.log"
    fresh = logs / "build-widget-1.log"
    stale.write_text("OLD single-step build\n")
    fresh.write_text("NEW multi-step build step 1\n")
    old = fake_clock.time() - 100                                       # an mtime long before `fresh`'s
    os.utime(stale, (old, old))                                         # stale is older
    path, tail = life.logs(comp)
    assert path == str(fresh) and any("NEW multi-step" in ln for ln in tail)


def test_logs_for_a_radio_use_that_instances_start_log(tmp_path):
    # W4: a radio's caller (the log page's ?radio=) gets that instance's START log, never another radio's.
    import radios_fixture
    radios_fixture.write(tmp_path)                                       # r1 on 433, r2 on 868
    comp = Component(id="widget", name="Widget", kind=ComponentKind.SERVICE)
    life = _life(FakeSystem().system, tmp_path)
    logs = life.logs_dir(); logs.mkdir(parents=True, exist_ok=True)
    (logs / "start-widget-868-r2.log").write_text("run log r2\n")
    (logs / "start-widget-433-r1.log").write_text("run log r1\n")
    (logs / "build-widget.log").write_text("build log\n")
    assert life.logs(comp, rid="r2")[0] == str(logs / "start-widget-868-r2.log")
    assert life.logs(comp, rid="r1")[0] == str(logs / "start-widget-433-r1.log")


def test_log_announcer_records_details_and_emits_live_and_dedups(tmp_path):
    # the service announcer records one copy-pasteable line per new log into `details` AND
    # emits it live via _progress (the CLI printer), deduping repeat opens of the same file.
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    emitted: list = []
    svc._progress = emitted.append
    details: list = []
    p = "/home/u/loraham-pi-control/logs/build-meshcom-qemu-3.log"
    cb = svc._log_announcer("meshcom-qemu", details)
    cb("build-meshcom-qemu-3", p)
    cb("build-meshcom-qemu-3", p)                                       # same file -> not repeated
    assert details == [f"  [log] meshcom-qemu -> tail -f {p}"]
    assert emitted == [f"[log] meshcom-qemu -> tail -f {p}"]


def test_run_job_output_unverified_alone_is_unsafe(tmp_path):
    # an escaped descendant holding the output pipe open (output_unverified) makes the job UNSAFE even
    # when the DIRECT child exited 0 — a SUCCEEDED direct process does NOT prove a descendant stopped.
    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None,
                          redactor=None, should_cancel=None, low_priority=False):
            log_fh.write("built ok\n")
            return CommandResult(0, "", "", output_unverified=True)   # clean exit, pipe NOT proven drained

    res = run_job(_Runner(), name="build-x", argv=["true"], cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path))
    assert res.returncode == 0                                        # the direct child succeeded
    assert res.unsafe is True and res.unsafe_scope == "escaped-or-output-unverified"


def test_run_streaming_low_priority_two_directions(tmp_path):
    # MECHANISM: build/host-test work runs niced (+10, ionice best-effort); everything else —
    # service starts, post-start launchers, streamed clones — keeps the caller's priority.
    import os

    from lhpc.core.probes.backends import RealCommandRunner
    runner = RealCommandRunner()
    base = os.nice(0)
    # the kernel caps niceness at 19: a runner already at nice >= 10 measures 19
    for low, expected in ((True, min(base + 10, 19)), (False, base)):
        log = tmp_path / f"nice-{low}.log"
        with open(log, "w") as fh:
            r = runner.run_streaming(["python3", "-c", "import os; print(os.nice(0))"],
                                     timeout=30.0, log_fh=fh, low_priority=low)
        assert r.returncode == 0
        assert int(log.read_text().strip()) == expected, f"low_priority={low}"


def test_run_job_threads_low_priority_only_when_asked(tmp_path):
    # WIRING: run_job forwards the flag verbatim and DEFAULTS to normal priority, so only the
    # build/host-test call sites (which pass low_priority=True) get deprioritized — post-start
    # and adoption work must never inherit it implicitly.
    seen = []

    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None,
                          redactor=None, should_cancel=None, low_priority=False):
            seen.append(low_priority)
            return CommandResult(0, "", "")

    for kw in ({"low_priority": True}, {}):
        run_job(_Runner(), name="j", argv=["true"], cwd=None,
                logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path), **kw)
    assert seen == [True, False]


def test_run_job_log_write_failure_is_not_success(tmp_path):
    # a clean-exiting, fully-drained build whose LOG could not be persisted must NOT be SUCCEEDED — the
    # recorded evidence is incomplete (but it is not `unsafe`: cessation/draining were proven).
    class _Runner:
        def run_streaming(self, argv, timeout, log_fh, cwd=None, env=None,
                          redactor=None, should_cancel=None, low_priority=False):
            return CommandResult(0, "", "", log_write_failed=True)

    res = run_job(_Runner(), name="build-x", argv=["true"], cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path))
    assert not res.ok and res.returncode == 0 and res.log_write_failed is True
    assert not res.unsafe                                             # proven stop/drain -> not unsafe


def test_stop_without_process_identity(tmp_path):
    # No ownership record and no process identity -> nothing owned to stop.
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE)
    res = _life(FakeSystem().system, tmp_path).stop(comp)
    assert res.outcome.value == "already_stopped" and res.ok


def test_stop_no_matching_process(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     process=ProcessSpec(exec_name="nope"))
    res = _life(FakeSystem().system, tmp_path).stop(comp)
    assert res.outcome.value == "already_stopped" and res.ok


def test_logs_tails_component_log(tmp_path):
    log = tmp_path / "svc.log"
    log.write_text("\n".join(f"line{i}" for i in range(10)) + "\n")
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     log_paths=(str(log),))
    path, tail = _life(FakeSystem().system, tmp_path).logs(comp, lines=3)
    assert path == str(log) and tail == ["line7", "line8", "line9"]


def _start_log_comp():
    return Component(id="c", name="c", kind=ComponentKind.SERVICE)


def test_start_writes_a_band_suffixed_log_only_when_banded(tmp_path):
    # The `no run_argv` early return surfaces the resolved log path without spawning anything.
    from lhpc.core.model import Stack
    life = _life(FakeSystem().system, tmp_path)
    comp = _start_log_comp()
    stack = Stack(id="s", name="s", components=(comp,))
    banded = life.start(stack, comp, band="868")
    assert not banded.ok and banded.log_path.endswith("logs/start-c-868.log")
    plain = life.start(stack, comp)                            # band-agnostic -> plain name
    assert not plain.ok and plain.log_path.endswith("logs/start-c.log")


def test_start_log_resolves_exact_band_then_newest_then_plain(tmp_path):
    # The daemon runs one instance PER BAND at once, so each band gets its own captured log.
    # A band-less reader (`lhpc logs`, the GUI "logs" link) has no band to offer and must still
    # find something — the newest band's log — before falling back to the band-agnostic name.
    import os
    life = _life(FakeSystem().system, tmp_path)
    comp = _start_log_comp()
    d = tmp_path / "logs"
    d.mkdir(parents=True)
    assert life.start_log(comp) is None                       # nothing at all

    (d / "start-c.log").write_text("legacy\n")
    assert life.start_log(comp) == d / "start-c.log"          # 3. legacy fallback

    (d / "start-c-433-r1.log").write_text("433\n")          # the baseline list: r1 on 433, r2 on 868
    (d / "start-c-868-r2.log").write_text("868\n")
    os.utime(d / "start-c-433-r1.log", (1000, 1000))          # make 868 the newest
    os.utime(d / "start-c-868-r2.log", (2000, 2000))
    assert life.start_log(comp) == d / "start-c-868-r2.log"   # 2. newest band, not the legacy
    assert life.start_log(comp, "433") == d / "start-c-433-r1.log"   # 1. exact band wins


def test_start_log_skips_symlinked_band_entries(tmp_path):
    life = _life(FakeSystem().system, tmp_path)
    comp = _start_log_comp()
    d = tmp_path / "logs"
    d.mkdir(parents=True)
    (d / "start-c.log").write_text("legacy\n")
    (d / "start-c-868.log").symlink_to("start-c.log")
    assert life.start_log(comp) == d / "start-c.log"          # symlinked band entry ignored


def test_logs_reads_the_radios_start_log(tmp_path):
    life = _life(FakeSystem().system, tmp_path)
    comp = _start_log_comp()
    d = tmp_path / "logs"
    d.mkdir(parents=True)
    import radios_fixture
    radios_fixture.write(tmp_path)                                       # r2 on 868
    (d / "start-c-868-r2.log").write_text("a\nb\n")
    path, tail = life.logs(comp, lines=5, rid="r2")
    assert path == str(d / "start-c-868-r2.log") and tail == ["a", "b"]
    # still finds a legacy band-less log when that is all there is (pre-upgrade process)
    (d / "start-c-868-r2.log").unlink()
    (d / "start-c.log").write_text("legacy\n")
    path, tail = life.logs(comp, lines=5)
    assert path == str(d / "start-c.log") and tail == ["legacy"]


def test_tx_test_send_failure_is_handled(tmp_path):
    fake = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": b"STATS TXOK=0\n"},
                      unix_errors={"/fake/state/loraham/lora-r1.sock": "broken pipe"})   # r1: 433 on the baseline list
    res = _life(fake.system, tmp_path).run_daemon_tx_test("433", "X")
    assert not res.ok and "send failed" in res.detail


def test_tx_test_confirms_one_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)

    class StatefulUnix:
        def __init__(self):
            self.txok = 0
        def request(self, path, payload, timeout, max_bytes):
            return f"STATS UPTIME=1 RADIO=READY TXOK={self.txok}\n".encode()
        def send(self, path, payload, timeout):
            self.txok += 1   # the raw-socket write transmits one frame

    system = FakeSystem().system
    system.unix = StatefulUnix()
    res = _life(system, tmp_path).run_daemon_tx_test("433", "LHPC TX TEST")
    assert res.ok and res.txok_before == 0 and res.txok_after == 1


def test_tx_test_sends_and_counts_on_the_bands_radio(tmp_path, monkeypatch):
    # Stage L5 (W3): with a hardware list the one frame goes to 433's radio's data socket and TXOK is read from
    # that radio's CONF socket; the 0.13.x band sockets are never touched.
    import radios_fixture
    monkeypatch.setattr(time, "sleep", lambda s: None)
    radios_fixture.write(tmp_path)
    seen = []

    class StatefulUnix:
        txok = 0
        def request(self, path, payload, timeout, max_bytes):
            seen.append(("request", path))
            return f"STATS UPTIME=1 RADIO=READY TXOK={self.txok}\n".encode()
        def send(self, path, payload, timeout):
            seen.append(("send", path))
            self.txok += 1

    system = FakeSystem().system
    system.unix = StatefulUnix()
    res = _life(system, tmp_path).run_daemon_tx_test("433", "LHPC TX TEST")
    assert res.ok and (res.txok_before, res.txok_after) == (0, 1)
    assert ("send", "/fake/state/loraham/lora-r1.sock") in seen
    assert {p for _k, p in seen} == {"/fake/state/loraham/lora-r1.sock", "/fake/state/loraham/loraconf-r1.sock"}, seen


# --- quiet-step announce preamble + per-step-kind log discoverability ---------------


def test_run_job_announce_is_first_log_content_real_child(tmp_path):
    # The announce line is written+flushed into the OWNED log fd BEFORE the child spawns, so
    # it is the log's first content by construction — a `tail -f` never shows a bare 0-byte
    # file during a silent-for-minutes step (race-free: no ordering window exists).
    import sys
    from lhpc.core.probes import RealSystem
    ann = "[resolve] ESP32 platform + toolchain — output is quiet; watch the core dir grow"
    res = run_job(RealSystem().runner, name="build-x",
                  argv=[sys.executable, "-c", "print('CHILD-OUTPUT')"], cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path),
                  announce=ann)
    assert res.ok
    text = (tmp_path / "logs" / "build-x.log").read_text()
    assert text.partition("\n")[:2] == (ann, "\n")                 # the first line, whole
    assert "CHILD-OUTPUT" in text[len(ann):]


def test_run_job_announce_first_with_buffered_fake_runner(tmp_path):
    # Buffered (fake) runners write output at completion — the announce still leads.
    argv = ["echo", "hi"]
    fake = FakeSystem(commands={tuple(argv): CommandResult(0, "hi\n", "")})
    res = run_job(fake.system.runner, name="t", argv=argv, cwd=None,
                  logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path),
                  announce="[fetch] big quiet download")
    assert res.ok
    assert (tmp_path / "logs" / "t.log").read_text() == "[fetch] big quiet download\nhi\n"


def test_run_job_without_announce_log_unchanged(tmp_path):
    argv = ["echo", "hi"]
    fake = FakeSystem(commands={tuple(argv): CommandResult(0, "hi\n", "")})
    run_job(fake.system.runner, name="t", argv=argv, cwd=None,
            logs_dir=tmp_path / "logs", paths=Paths(runtime_root=tmp_path))
    assert (tmp_path / "logs" / "t.log").read_text() == "hi\n"


def test_build_step_announce_substituted_and_written(tmp_path):
    # A build step's `announce` is {runtime}/{source}-substituted like argv/env and lands as
    # the step log's first content; on_log_open still fires (both discoverability channels).
    argv = ("echo", "ok")
    fake = FakeSystem(commands={argv: CommandResult(0, "ok\n", "")})
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     build_steps=({"argv": list(argv),
                                   "announce": "[resolve] watch {runtime}/build/tools grow"},))
    life = _life(fake.system, tmp_path)
    seen: list = []
    res = life.build(comp, on_log_open=lambda n, p: seen.append(p))
    assert res.ok and seen
    text = (life.logs_dir() / "build-c.log").read_text()
    assert text.partition("\n")[:2] == (f"[resolve] watch {tmp_path}/build/tools grow", "\n")   # the first line, whole


def test_build_step_announce_bad_placeholder_is_typed_failure(tmp_path):
    comp = Component(id="c", name="c", kind=ComponentKind.SERVICE,
                     build_steps=({"argv": ["echo"], "announce": "watch {nope} grow"},))
    res = _life(FakeSystem().system, tmp_path).build(comp)
    assert not res.ok and "unresolved placeholder" in " ".join(res.tail)


def test_logs_resolves_newest_post_and_adopt_logs(tmp_path, fake_clock):
    # Item B contract: `lhpc logs <comp>` resolves to the SAME newest file a `[log] … tail -f`
    # line announced — including a detached post runner's log and the adoption clone log.
    import os
    comp = Component(id="widget", name="Widget", kind=ComponentKind.SERVICE)
    life = _life(FakeSystem().system, tmp_path)
    logs = life.logs_dir(); logs.mkdir(parents=True, exist_ok=True)
    t = fake_clock.time()                                       # mtimes only order the logs
    start = logs / "start-widget.log"; start.write_text("old start\n")
    post = logs / "post-widget-123-456.log"; post.write_text("retry window\n")
    adopt = logs / "adopt-widget.log"; adopt.write_text("clone progress\n")
    os.utime(start, (t - 100, t - 100))
    os.utime(post, (t - 50, t - 50))
    os.utime(adopt, (t, t))
    path, tail = life.logs(comp)
    assert path == str(adopt) and tail == ["clone progress"]
    os.utime(post, (t + 10, t + 10))                      # post runner wrote most recently
    path2, _ = life.logs(comp)
    assert path2 == str(post)
    # A sibling component's post log never leaks in (prefix rule needs the full '<comp>-').
    other = logs / "post-widget2-1-2.log"; other.write_text("other comp\n")
    os.utime(other, (t + 100, t + 100))
    path3, _ = life.logs(comp)
    assert path3 == str(post)


def test_spawn_job_refuses_an_uncontained_start_log_without_raising(tmp_path):
    from lhpc.core.paths import PathContainmentError

    def spawn(argv, log, cwd=None, env=None):
        raise PathContainmentError("log escaped the runtime root")
    life = Lifecycle(Paths(runtime_root=tmp_path), (), Config(values={}), FakeSystem().system,
                     spawn=spawn)
    assert life.spawn_job("web-start-x", ["true"], str(tmp_path)) == (None, None)
