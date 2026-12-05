"""`lhpc doctor`'s full text on five fixed boxes (tests/doctor_boxes.py), through the CLI entry: the exact output
and exit code of each, recorded before the findings model replaces doctor's line list, so that change keeps the
text byte-identical (docs/cli.md#doctor). `<tmp>` stands for the test's temporary directory."""
import pytest
from doctor_boxes import doctor_box

from lhpc.adapters.cli import main as cli

TEXT = {
    "H": (0, """\
OK    doctor: bounded checks only (no init, no RF; contacts only a configured gpsd).
runtime root: present (<tmp>/rt)
  operator: DL9OP
  systemctl: responds (running)
  systemctl --user: responds (running)
  clock: verified (certificates may be issued)
  disk /: 20.0 GiB free of 32 GiB: ok
  server certificate: valid until 2027-06-01 (fixed)
  git: present
  /dev/spidev0.0: present (character device)
  /dev/gpiochip0: present (character device)
  SPI chip selects: config.txt kernel, running kernel kernel — they agree
  SPI user alpha/alpha-d: built with kernel chip selects
  USB udev rule: current
  spi_ch341 kernel module: not loaded
  group plugdev: the controller has it
  libusb: loaded (libusb-1.0.so.0)
  port 1-1: no kernel driver holds the stick
  port 1-1: the device node is readable and writable
  port 1-2: no kernel driver holds the stick
  port 1-2: the device node is readable and writable
  r3: stick present on port 1-2
  r3: hotplug not known (no note from this start)
  r4: stick present on port 1-1
  r4: hotplug not known (no note from this start)
  configured sources: 2 present
  dependencies: all declared system/build prerequisites satisfied
  (not executed by LHPC — run it yourself)
  maintenance deferred-apply: ok at 2026-12-01T10:00:00Z
  maintenance crl-refresh: ok at 2026-12-01T10:00:00Z
  maintenance clock-normalise: ok at 2026-12-01T10:00:00Z
  maintenance start-logs: ok at 2026-12-01T10:00:00Z
  maintenance controller-logs: ok at 2026-12-01T10:00:00Z
  maintenance rf-logs: ok at 2026-12-01T10:00:00Z
  maintenance attention: ok at 2026-12-01T10:00:00Z
  components: not-installed=2
  observed resource conflicts: 0

Next:
  lhpc status
  lhpc status --versions
"""),
    "A": (1, """\
ERR   doctor: required dependencies missing; bounded checks only (no init, no RF; contacts only a configured gpsd).
runtime root: present (<tmp>/rt)
  operator: not configured (set in runtime config/local.toml)
  systemctl: not found
  systemctl --user: not found
    for autostart at boot run: loginctl enable-linger op
  clock: verified (certificates may be issued)
  gps time: a gpsd runs outside its systemd service and chrony has no GPS samples (reach 0) — a gpsd started by hand cannot feed chrony; stop it and run `sudo systemctl start gpsd`
  disk /: 0.1 GiB free of 32 GiB: critical (/: 0.1 GiB free)
 !server certificate: EXPIRED on 2026-01-01 (fixed)
    renew it: lhpc webserver tls-renew
 !client certificate 'phone': expires in 3 days: reissue it: lhpc webserver cert reissue phone
 !client-certificate list: repair needed: index.txt names a missing certificate
  git: MISSING — sudo apt-get install -y git
  nginx: not installed (optional — the web console over TLS: sudo apt-get install -y nginx)
  /dev/spidev0.0: absent
  /dev/gpiochip0: absent
    normal on a PC: only SPI radios on a Pi's GPIO header use it
  SPI chip selects: config.txt kernel, running kernel soft — SPI stacks are refused: reboot required: config.txt asks for kernel SPI chip selects, but the running kernel booted with soft
  SPI user alpha/alpha-d: alpha-d was built from 0123456789, which predates kernel chip selects (709bb99b2): update it (`lhpc update alpha --yes`) before starting it with kernel chip selects (checked at start only with kernel chip selects)
  USB udev rule: missing (run the copybox)
  spi_ch341 kernel module: not loaded
  group plugdev: not granted (run the copybox)
  libusb: missing (libusb-1.0.so.0 not found); detect is off
  port 1-3: no kernel driver holds the stick
  port 1-3: no access to the device node (run the copybox)
  r3: stick not found
  r3: hotplug not known (no note from this start)
  r4: stick not found
  r4: hotplug not known (no note from this start)
  meshtastic spi backend: unsupported on x86_64 (needs SPI)
  reticulum spi backend: unsupported on x86_64 (needs SPI)
  configured sources: 1 present, 1 missing
  alpha: unmet dependencies
    [system] libfoo — not installed | run yourself: sudo apt-get install -y libfoo
    [build] alpha's build — not built | run yourself: lhpc install alpha --yes
  (not executed by LHPC — run it yourself)
  alpha: binary install unsafe — files of the receipt are missing on disk
    | run yourself: lhpc install alpha --yes
  meshtastic: installed, unproven since the daemon changed (re-pair it)
 !maintenance crl-refresh: FAILED at 2026-12-01T10:00:00Z — disk full
  maintenance deferred-apply: ok at 2026-12-01T10:00:00Z
  maintenance clock-normalise: ok at 2026-12-01T10:00:00Z
  maintenance start-logs: ok at 2026-12-01T10:00:00Z
  maintenance controller-logs: ok at 2026-12-01T10:00:00Z
  maintenance rf-logs: ok at 2026-12-01T10:00:00Z
  maintenance attention: ok at 2026-12-01T10:00:00Z
  components: not-installed=2
  observed resource conflicts: 1
    `lhpc status` names them

  ! BOOT RESTORE WILL BE SKIPPED — the managed units differ from what this version renders
    stacks will NOT come back after a reboot until this is repaired:
      lhpc self-update --repair-integration

  ! FIREWALL RE-APPLY REQUIRED — the installed firewall helper is older than this version's
    run, before you reboot:
      sudo lhpc firewall apply

  ! AP lhpc-ap: the firewall drops its clients' DHCP and DNS
    run:
      lhpc firewall allow-ap
      sudo lhpc firewall apply

  ! POSITION SOURCE DISABLED — [gps] source 'sky' is not a source
    stacks that would use GPS will start without a position:
      lhpc gps --source <auto|off|gpsd|nmea|fixed>

  ! alpha has old per-stack position values on disk (latitude, longitude)
    they are IGNORED — `lhpc gps` is authoritative for every stack
Install the missing dependencies:
  sudo apt-get install -y git
  sudo apt-get install -y nginx
  sudo apt-get install -y libfoo

Next:
  lhpc status
  lhpc status --versions
"""),
    "B": (0, """\
OK    doctor: bounded checks only (no init, no RF; contacts only a configured gpsd).
runtime root: present (<tmp>/rt)
  operator: DL9OP
  systemctl: responds (running)
  systemctl --user: responds (running)
  clock: NOT verified — the clock is not synchronised (no time source has set it yet); certificate operations refuse while the clock remains unverified; resolve the clock or verification problem, or use --accept-unverified-clock
  gps time: chrony has no GPS samples yet (gpsd runs as its service; the receiver may have no fix)
  disk /: 1.5 GiB free of 32 GiB: low (/: 1.5 GiB free)
 !server certificate: valid until 2029-01-01, longer than browsers accept (fixed)
  git: present
  /dev/spidev0.0: present (character device)
  /dev/gpiochip0: present (character device)
  SPI chip selects: config.txt kernel, running kernel kernel — they agree
  USB udev rule: cannot be read
  spi_ch341 kernel module: not loaded
  group plugdev: the groups cannot be read
  libusb: cannot be judged (ldconfig unreadable); detect is off
  USB devices: the device list cannot be read
  r3: stick presence cannot be judged (USB devices cannot be listed)
  r3: hotplug not known (no note from this start)
  r4: stick presence cannot be judged (port 1-1 or the device list cannot be read)
  r4: hotplug not known (no note from this start)
  configured sources: 0 present, 2 missing
  alpha: unmet dependencies
    [system] libgui — not installed | run yourself: sudo apt-get install -y libgui
  (not executed by LHPC — run it yourself)
  maintenance: never run — the console runs it every 60 s or 300 s while it runs; until then no log is cut on a schedule and nothing is refreshed
  components: not-installed=2
  observed resource conflicts: 0

  ! boot restore runs on units proven by release 0.14.8

  ! gpsd at 127.0.0.1:2947 is not answering — connection refused
    a stack with GPS on will refuse to start:
      sudo systemctl status gpsd
Install the missing dependencies:
  sudo apt-get install -y libgui

Next:
  lhpc status
  lhpc status --versions
"""),
    "C": (0, """\
OK    doctor: bounded checks only (no init, no RF; contacts only a configured gpsd).
runtime root: present (<tmp>/rt)
  operator: DL9OP
  systemctl: responds (running)
  systemctl --user: responds (running)
  clock: verified (certificates may be issued)
  gps time: not known (chronyc sources unreadable)
  disk /: 20.0 GiB free of 32 GiB: ok
  certificates: unreadable (server-ca/ca.crt: not a certificate)
  git: present
  /dev/spidev0.0: present (character device)
  /dev/gpiochip0: present (character device)
  SPI chip selects: config.txt kernel, running kernel kernel — they agree
  USB: no USB radio in the hardware list
  configured sources: 0 present, 2 missing
  dependencies: all declared system/build prerequisites satisfied
  (not executed by LHPC — run it yourself)
  maintenance: never run — the console runs it every 60 s or 300 s while it runs; until then no log is cut on a schedule and nothing is refreshed
  components: not-installed=2
  observed resource conflicts: 0

  ! gpsd at 127.0.0.1:2947 answers but owns NO receiver
    it will deliver no position at all; re-attach the device:
      sudo gpsdctl add /dev/ttyACM0      # its path

Next:
  lhpc status
  lhpc status --versions
"""),
    "R": (0, """\
OK    doctor: bounded checks only (no init, no RF; contacts only a configured gpsd).
runtime root: absent (run lhpc bootstrap) (<tmp>/absent)
  operator: DL9OP
  systemctl: responds (running)
  systemctl --user: responds (running)
  clock: verified (certificates may be issued)
  disk /: 20.0 GiB free of 32 GiB: ok
  git: present
  /dev/spidev0.0: present (character device)
  /dev/gpiochip0: present (character device)
  SPI chip selects: config.txt kernel, running kernel kernel — they agree
  USB: no USB radio in the hardware list
  configured sources: 0 present, 2 missing
  dependencies: all declared system/build prerequisites satisfied
  (not executed by LHPC — run it yourself)
  maintenance: never run — the console runs it every 60 s or 300 s while it runs; until then no log is cut on a schedule and nothing is refreshed
  components: not-installed=2
  observed resource conflicts: 0

Next:
  lhpc status
  lhpc status --versions
"""),
}


def _doctor(monkeypatch, tmp_path, capsys, name):
    svc = doctor_box(monkeypatch, tmp_path, name)
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: svc)
    rc = cli.main(["doctor"])
    cap = capsys.readouterr()
    return rc, cap.out.replace(str(tmp_path), "<tmp>"), cap.err


def test_doctor_prints_a_healthy_boxs_full_text(monkeypatch, tmp_path, capsys):
    """intended: every ok line, the dependencies satisfied, maintenance ok, no block; exit 0."""
    assert _doctor(monkeypatch, tmp_path, capsys, "H") == (*TEXT["H"], "")


@pytest.mark.parametrize("name", ["A", "B", "C", "R"])
def test_doctor_prints_each_faulty_boxs_full_text(monkeypatch, tmp_path, capsys, name):
    """intended: each box's lines, blocks and install commands in doctor's order; exit 1 only for box A, which has
    the reasons that make doctor non-OK (a required dependency, a full disk, an expired server certificate, a
    firewall to re-apply)."""
    assert _doctor(monkeypatch, tmp_path, capsys, name) == (*TEXT[name], "")
