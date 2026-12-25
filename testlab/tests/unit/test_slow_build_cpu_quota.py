"""The slow-build lane's per-run CPU quota (testlab/slowbuild/cpu_quota.py, flake F13): SLOW_CPUS =
min(0.25, floor_2dp(0.85 x W1 / Z_cpu)), W1 the calibration's cpu build at --cpus 1 on this runner, Z_cpu the newest
zero2w cpu_s of the current workload. The timed build itself runs on CI (an arm runner with docker); here it is
replaced by its measured seconds, or `docker` by a stand-in that fails or hangs."""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import re
import select
import signal
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "slowbuild" / "cpu_quota.py"
_spec = importlib.util.spec_from_file_location("cpu_quota", _PATH)
cpu_quota = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cpu_quota)


def test_the_current_workload_names_a_zero_calibration():
    """The hash is calibrate.sh's: were it computed otherwise, no zero2w row would carry it and the lane's step would
    refuse."""
    rows = tomllib.loads(cpu_quota.BASELINE.read_text())["calibration"]
    assert cpu_quota.workload() in {r["workload"] for r in rows if r.get("source") == "zero2w"}


@pytest.mark.parametrize("w1, z_cpu, want", [
    (19.0, 99.3, 0.16),        # the faster runner of testlab 43626338096: 75.9 s at 0.25 CPUs is ~19 s of CPU
    (28.9, 99.7, 0.24),        # the runner the fixed 0.25 was sized on (57.8 s at 0.5 CPUs)
    (27.6, 99.3, 0.23),        # testlab 43852504845's runner: 0.236 at 3 places, enforced as 0.24
    (40.0, 99.3, 0.25),        # a slower runner: the ceiling holds, the throttle never loosens
    (11.68, 99.3, 0.09),       # floored to 2 places, never rounded up
    (13.0, 85.0, 0.13),        # exactly on a hundredth: binary floats give 12.999... and floored it to 0.12
    (2.0, 17.0, 0.1),          # 0.85 x 2 / 17 is exactly 0.1 (floats: 0.09999...)
    (0.1, 8.5, 0.01),          # the smallest quota, exactly on it: floats floored it to 0, a refused run
])
def test_the_quota_keeps_the_margin_under_the_ceiling(w1, z_cpu, want):
    assert cpu_quota.quota(w1, z_cpu) == want


def test_the_quota_is_whole_hundredths_as_the_engine_enforces_it():
    """--cpus is enforced in hundredths (testlab 43852504845: 0.236 became cpu.max 24000 100000 and the lane's check
    refused it): every quota the step prints is a whole number of hundredths, so cpu.max is the quota as given."""
    for tenth_s in range(50, 400):
        q = cpu_quota.quota(tenth_s / 10, 99.3)
        assert re.fullmatch(r"0\.\d{1,2}", str(q)), q


def test_a_throttled_build_at_the_quota_is_at_least_the_zeros_time():
    """The point of the quota: W1 / q (the throttled build, CPU-time bound) is at or above the Zero's cpu_s."""
    for w1 in (5.0, 11.68, 19.0, 28.9):
        q = cpu_quota.quota(w1, 99.3)
        assert w1 / q >= 99.3 / cpu_quota.MARGIN * 0.999


def test_the_newest_zero_row_of_the_workload_decides():
    rows = [{"source": "zero2w", "workload": "sha256:w", "cpu_s": 98.0, "date": dt.date(2026, 10, 3)},
            {"source": "zero2w", "workload": "sha256:w", "cpu_s": 99.5, "date": dt.date(2026, 10, 4)},
            {"source": "zero2w", "workload": "sha256:other", "cpu_s": 50.0, "date": dt.date(2026, 10, 9)},
            {"source": "throttled-ci", "workload": "sha256:w", "cpu_s": 10.0, "date": dt.date(2026, 10, 9)}]
    assert cpu_quota.zero_cpu_s(rows, "sha256:w") == 99.5


@pytest.mark.parametrize("rows, why", [
    ([], "no zero2w [[calibration]] for sha256:w"),
    ([{"source": "zero2w", "workload": "sha256:w", "cpu_s": "fast", "date": dt.date(2026, 10, 4)}], "no usable cpu_s"),
    ([{"source": "zero2w", "workload": "sha256:w", "cpu_s": 0, "date": dt.date(2026, 10, 4)}], "no usable cpu_s"),
])
def test_without_a_usable_zero_row_the_step_refuses_by_name(rows, why):
    with pytest.raises(SystemExit, match=re.escape(why)):
        cpu_quota.zero_cpu_s(rows, "sha256:w")


def test_the_step_prints_the_quota_for_the_job_env(monkeypatch, capsys):
    monkeypatch.setattr(cpu_quota, "measure_w1", lambda image, name="": 19.0)
    assert cpu_quota.main(["--image", "lhpc-testlab:ci"]) == 0
    out, err = capsys.readouterr()
    z = cpu_quota.zero_cpu_s(tomllib.loads(cpu_quota.BASELINE.read_text())["calibration"], cpu_quota.workload())
    assert out == f"SLOW_CPUS={cpu_quota.quota(19.0, z)}\n"
    assert "W1 19.0 s at --cpus 1" in err and f"Zero cpu_s {z} s" in err


def _docker(tmp_path, monkeypatch, body: str, rm: str = "sys.exit(0)"):
    """A stand-in `docker` first on PATH: it records each call's argv (one line each); `run` then runs `body`, any
    other subcommand (the `rm -f` of a container) runs `rm`."""
    exe = tmp_path / "bin" / "docker"
    exe.parent.mkdir()
    exe.write_text(f"#!{sys.executable}\nimport sys\n"
                   f"open({str(tmp_path / 'calls')!r}, 'a').write('\\0'.join(sys.argv[1:]) + '\\n')\n"
                   f"if sys.argv[1] != 'run':\n    {rm}\n{body}")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}:{__import__('os').environ['PATH']}")
    return lambda: [line.split("\0") for line in (tmp_path / "calls").read_text().splitlines()]


def test_the_timed_build_runs_as_root_and_a_failed_make_ends_the_script(tmp_path, monkeypatch):
    """The lane's container runs as root; the image's default user could not enter the 0700 work dir, and a make that
    failed there still printed a time (W1 0.01 s with a non-root image). Now root, and `set -e` before the timing."""
    calls = _docker(tmp_path, monkeypatch, "print('100.0 127.5')\n")
    assert cpu_quota.measure_w1("img") == 27.5
    [got] = calls()                                   # one run, nothing to remove
    assert got[got.index("--user") + 1] == "root" and got.index("--user") < got.index("img")
    assert got[-1].split("; ")[0] == "set -e"


def test_the_build_time_is_the_stamps_difference_in_decimal(tmp_path, monkeypatch):
    _docker(tmp_path, monkeypatch, "print('1763370689.205073 1763370693.605073')\n")
    w1 = cpu_quota.measure_w1("img")
    assert w1 == 4.4                                 # floats: 4.3999998569488525
    assert cpu_quota.quota(w1, 17.0) == 0.22         # which the quota floored to 0.21


@pytest.mark.parametrize("out", ["", "127.5", "start end", "nan 127.5", "127.5 100.0"],
                         ids=["nothing", "one-stamp", "not-numbers", "nan", "end-before-start"])
def test_a_build_that_prints_no_usable_times_is_a_stop_naming_the_command_and_its_output(tmp_path, monkeypatch, out):
    _docker(tmp_path, monkeypatch, f"print({out!r})\n")
    with pytest.raises(SystemExit) as stop:
        cpu_quota.measure_w1("img")
    why = str(stop.value)
    assert why.split(":", 1)[1].startswith(" the timed build printed no start and end time: docker run ")  # rule-10: the STOP's head names the case, its command follows
    assert f"stdout: {out}" in why


def test_a_failed_timed_build_is_a_stop_naming_the_command_and_its_output(tmp_path, monkeypatch):
    _docker(tmp_path, monkeypatch, "print('partial', flush=True)\n"
                                   "sys.stderr.write('make: *** /w: Permission denied.  Stop.\\n')\nsys.exit(2)\n")
    with pytest.raises(SystemExit) as stop:
        cpu_quota.measure_w1("img")
    why = str(stop.value)
    assert "the timed build failed (rc 2): docker run " in why and " img bash -c " in why
    assert "stdout: partial" in why and "Permission denied" in why


@pytest.mark.wallclock("a real stand-in hangs past the step's bound (0.5 s here, from its own word that it runs)")
def test_a_timed_build_that_hangs_is_a_stop_after_its_bound_and_its_container_is_removed(tmp_path, monkeypatch):
    """Ending the client does not end its container (G1-TC-T3-RE B1: it kept building after the STOP): the run is
    named, and that name is removed after the bound. The stand-in says through a FIFO that it runs, its output written;
    only then does its start return and the bound begin, so a slow start of it on a busy PC is not in the bound."""
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    calls = _docker(tmp_path, monkeypatch, "import time\nprint('started', flush=True)\n"
                                           f"open({str(ready)!r}, 'w').write('r')\ntime.sleep(60)\n")
    real = subprocess.Popen

    def popen(argv, **kw):
        proc = real(argv, **kw)
        if argv[1] == "run" and not select.select([said], [], [], 30)[0]:   # wallclock: hang guard only; the byte ends the wait
            proc.kill()
            proc.wait()
            pytest.fail("the timed build never started")
        return proc
    monkeypatch.setattr(subprocess, "Popen", popen)
    with open(ready, "r+b", buffering=0) as said, pytest.raises(SystemExit) as stop:   # both ends: no open blocks
        cpu_quota.measure_w1("img", timeout=0.5)
    why = str(stop.value)
    assert "the timed build did not end within 0.5 s: docker run " in why and "stdout: started" in why
    run, rm = calls()
    assert run[0] == "run" and rm == ["rm", "-f", run[run.index("--name") + 1]]


@pytest.mark.wallclock("a real stand-in hangs past the step's bound (0.5 s here)")
@pytest.mark.parametrize("rm, said", [
    ("sys.stderr.write('Error: No such container: x\\n'); sys.exit(1)", False),          # gone already: nothing to say
    ("sys.stderr.write('Cannot connect to the Docker daemon\\n'); sys.exit(1)", True),   # not removed: said
])
def test_a_removal_that_fails_is_said_unless_the_container_is_gone(tmp_path, monkeypatch, capsys, rm, said):
    _docker(tmp_path, monkeypatch, "import time\ntime.sleep(60)\n", rm=rm)
    with pytest.raises(SystemExit):
        cpu_quota.measure_w1("img", timeout=0.5, name="quota-x")
    err = capsys.readouterr().err
    assert ("container quota-x may still be running: docker rm -f: Cannot connect to the Docker daemon" in err) is said


@pytest.mark.wallclock("a real sizing program and its stand-in build; the waits are bounded at 10 s (hang guards)")
def test_a_term_to_the_sizing_program_removes_its_container(tmp_path, monkeypatch):
    """G1-TC-T3-RE2 B1: a TERM ended the program without its cleanup, and the container kept building. Through the
    step's command line; the stand-in build says it runs through a FIFO the test holds open."""
    ready = tmp_path / "ready"
    os.mkfifo(ready)
    fd = os.open(ready, os.O_RDWR)                       # a reader from the start: the stand-in's open never blocks
    calls = _docker(tmp_path, monkeypatch, f"open({str(ready)!r}, 'w').write('r')\nimport time\ntime.sleep(60)\n")
    proc = subprocess.Popen([sys.executable, str(_PATH), "--image", "img", "--name", "quota-x"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert select.select([fd], [], [], 10)[0], "the timed build never started"
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=10)
        assert proc.returncode == 128 + signal.SIGTERM
        run, rm = calls()
        assert run[run.index("--name") + 1] == "quota-x" and rm == ["rm", "-f", "quota-x"]
    finally:
        os.close(fd)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
