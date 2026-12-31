"""`lhpc doctor`'s findings (lhpc/core/doctor_findings.py; `ActionResult.data["findings"]`): each line doctor
reports carries its group, severity and fixes, and `ok` follows the findings (an error makes doctor non-OK). Driven
on the five fixed boxes of tests/doctor_boxes.py, whose full CLI text tests/cli/test_doctor_text.py pins."""
import dataclasses
import getpass
import json

import pytest
from doctor_boxes import BOXES, PKI, doctor_box

from lhpc.core import pki, platforms
from lhpc.core.config import GpsConfig
from lhpc.core.probes.backends import CommandResult

REPAIR = "lhpc self-update --repair-integration"
NON_USB_KEYS = {
    "runtime-root", "operator", "settings-entries", "systemctl", "systemctl-user", "clock", "gps-time", "disk", "certs-unreadable",
    "server-cert", "client-cert", "client-cert-list", "controller-dep", "char-device", "spi-chip-selects", "spi-user",
    "platform-support", "sources", "stack-deps", "deps-satisfied", "deps-note", "binary-receipt",
    "meshtastic-web-client", "maintenance-never", "maintenance-failed", "maintenance-ok", "components", "conflicts",
    "boot-restore", "boot-restore-compatible", "firewall-reapply", "ap-firewall-gap", "gps-disabled", "gpsd-down",
    "gpsd-no-receiver", "gps-legacy"}
ERR_KEYS = {"controller-dep", "disk", "server-cert", "firewall-reapply"}


def _doctor(monkeypatch, tmp_path, name):
    tmp_path.mkdir(exist_ok=True)                  # a test that builds two boxes gives each its own directory
    res = doctor_box(monkeypatch, tmp_path, name).doctor()
    return res, res.data.get("findings", [])


def _one(findings, key, anchor=""):
    """The one finding of `key` whose text holds `anchor`."""
    hits = [f for f in findings if f["key"] == key and anchor in f["text"]]
    assert len(hits) == 1, (key, anchor, [f["text"] for f in findings if f["key"] == key])
    return hits[0]


def _fault(monkeypatch, svc, reason):
    """Box H with one of the four faults that make doctor non-OK."""
    if reason == "controller-dep":
        monkeypatch.setattr(svc, "controller_system_deps", lambda: [{"deps": [
            {"what": "git", "satisfied": False, "required": True, "install": "sudo apt-get install -y git",
             "purpose": "source checkouts"}]}])
    elif reason == "disk":
        monkeypatch.setattr(svc, "disk_health", lambda: [{"path": "/", "total_b": 32 << 30, "free_b": 1 << 26,
                                                          "total_inodes": 0, "free_inodes": 0, "level": "critical",
                                                          "reason": "bytes"}])
    elif reason == "server-cert":
        monkeypatch.setattr(pki, "pki_status", lambda paths: {**PKI["H"], "server_cert": PKI["A"]["server_cert"]})
    else:
        monkeypatch.setattr(svc, "firewall_reapply_notice", lambda: {"text": "stale helper",
                                                                     "commands": ["sudo lhpc firewall apply"]})


@pytest.mark.parametrize("reason", sorted(ERR_KEYS))
def test_each_error_makes_doctor_not_ok(monkeypatch, tmp_path, reason):
    """intended: each of the four errors is an err finding of its key, and doctor is then not OK."""
    svc = doctor_box(monkeypatch, tmp_path, "H")
    _fault(monkeypatch, svc, reason)
    res = svc.doctor()
    findings = res.data.get("findings", [])
    assert [f["severity"] for f in findings if f["key"] == reason] == ["err"]
    assert res.ok is False


def test_warnings_and_infos_alone_keep_doctor_ok(monkeypatch, tmp_path):
    """intended: box B has warnings (its server certificate over the cap among them) and no error: doctor is OK."""
    res, findings = _doctor(monkeypatch, tmp_path, "B")
    assert _one(findings, "server-cert")["severity"] == "warn"
    assert [f["key"] for f in findings if f["severity"] == "err"] == []
    assert res.ok is True


SEVERITY_ROWS = [
    ("H", "runtime-root", "", "system", "ok"), ("R", "runtime-root", "", "system", "warn"),
    ("H", "operator", "", "system", "ok"), ("A", "operator", "", "system", "warn"),
    ("B", "settings-entries", "[webserver] prot", "system", "warn"),
    ("H", "systemctl", "", "system", "ok"), ("A", "systemctl", "", "system", "warn"),
    ("H", "systemctl-user", "", "system", "ok"), ("A", "systemctl-user", "", "system", "warn"),
    ("H", "clock", "", "system", "ok"), ("B", "clock", "", "system", "info"),
    ("A", "gps-time", "", "gps", "warn"), ("B", "gps-time", "", "gps", "info"), ("C", "gps-time", "", "gps", "info"),
    ("H", "disk", "", "system", "ok"), ("B", "disk", "", "system", "info"), ("A", "disk", "", "system", "err"),
    ("C", "certs-unreadable", "", "certs", "warn"),
    ("H", "server-cert", "", "certs", "ok"), ("B", "server-cert", "", "certs", "warn"),
    ("A", "server-cert", "", "certs", "err"),
    ("A", "client-cert", "", "certs", "warn"), ("A", "client-cert-list", "", "certs", "warn"),
    ("H", "controller-dep", "git", "packages", "ok"), ("A", "controller-dep", "git", "packages", "err"),
    ("A", "controller-dep", "nginx", "packages", "info"),
    ("H", "char-device", "gpiochip0", "hardware", "ok"), ("A", "char-device", "gpiochip0", "hardware", "info"),
    ("H", "spi-chip-selects", "", "hardware", "ok"), ("A", "spi-chip-selects", "", "hardware", "warn"),
    ("H", "spi-user", "", "hardware", "ok"), ("A", "spi-user", "", "hardware", "warn"),
    ("H", "usb-rule-current", "", "hardware", "ok"), ("A", "usb-rule-missing", "", "hardware", "warn"),
    ("B", "usb-rule-unknown", "", "hardware", "warn"),
    ("H", "usb-plugdev-member", "", "hardware", "ok"), ("A", "usb-plugdev-absent", "", "hardware", "warn"),
    ("B", "usb-plugdev-unknown", "", "hardware", "warn"),
    ("H", "usb-libusb-present", "", "hardware", "ok"), ("A", "usb-libusb-absent", "", "hardware", "warn"),
    ("B", "usb-libusb-unknown", "", "hardware", "warn"),
    ("H", "usb-access-present", "1-1", "hardware", "ok"), ("A", "usb-access-absent", "", "hardware", "warn"),
    ("H", "usb-presence-present", "r4", "hardware", "ok"), ("A", "usb-presence-absent", "r3", "hardware", "warn"),
    ("B", "usb-presence-unknown", "r3", "hardware", "warn"), ("B", "usb-listing-unknown", "", "hardware", "warn"),
    ("H", "usb-module-absent", "", "hardware", "info"), ("H", "usb-binding-absent", "1-1", "hardware", "info"),
    ("C", "usb-no-usb", "", "hardware", "info"),
    ("A", "platform-support", "meshtastic", "hardware", "info"),
    ("H", "sources", "", "packages", "ok"), ("A", "sources", "", "packages", "warn"),
    ("A", "stack-deps", "", "packages", "warn"), ("B", "stack-deps", "", "packages", "info"),
    ("H", "deps-satisfied", "", "packages", "ok"), ("H", "deps-note", "", "packages", "info"),
    ("A", "binary-receipt", "", "packages", "warn"), ("A", "meshtastic-web-client", "", "stacks", "warn"),
    ("B", "maintenance-never", "", "maint", "info"), ("A", "maintenance-failed", "", "maint", "warn"),
    ("H", "maintenance-ok", "crl-refresh", "maint", "ok"),
    ("H", "components", "", "stacks", "ok"), ("H", "conflicts", "", "stacks", "ok"),
    ("A", "conflicts", "", "stacks", "warn"),
    ("A", "boot-restore", "", "boot", "warn"), ("B", "boot-restore-compatible", "", "boot", "info"),
    ("A", "firewall-reapply", "", "boot", "err"), ("A", "ap-firewall-gap", "", "boot", "warn"),
    ("A", "gps-disabled", "", "gps", "warn"), ("B", "gpsd-down", "", "gps", "warn"),
    ("C", "gpsd-no-receiver", "", "gps", "warn"), ("A", "gps-legacy", "", "gps", "warn"),
]


@pytest.mark.parametrize("box, key, anchor, group, severity", SEVERITY_ROWS,
                         ids=[f"{r[0]}-{r[1]}-{r[4]}" for r in SEVERITY_ROWS])
def test_each_line_kind_has_its_group_and_severity(monkeypatch, tmp_path, box, key, anchor, group, severity):
    """intended: a good state ok, a neutral fact info, a bad or unknown state warn, the four non-OK reasons err."""
    f = _one(_doctor(monkeypatch, tmp_path, box)[1], key, anchor)
    assert (f["group"], f["severity"]) == (group, severity)


def _run(cmd, action, confirm=False):
    return {"kind": "run", "target": cmd, "confirm": confirm, "action": action}


def _copy(cmd):
    return {"kind": "copy", "target": cmd, "confirm": False, "action": ()}


def _link(page):
    return {"kind": "link", "target": page, "confirm": False, "action": ()}


FIX_ROWS = [
    ("A", "client-cert", "", [_run("lhpc webserver cert reissue phone", ("reissue", "phone"))]),
    ("A", "boot-restore", "", [_run(REPAIR, ("repair-integration",), confirm=True)]),
    ("B", "boot-restore-compatible", "", [_copy(REPAIR)]),
    ("A", "stack-deps", "", [_copy("sudo apt-get install -y libfoo"), _run("lhpc install alpha --yes",
                                                                           ("install", "alpha"))]),
    ("A", "binary-receipt", "", [_run("lhpc install alpha --source binary --yes", ("install", "alpha"))]),
    ("A", "spi-user", "", [_run("lhpc update alpha --yes", ("update", "alpha"))]),
    ("H", "spi-user", "", []),
    ("A", "controller-dep", "git", [_copy("sudo apt-get install -y git")]),
    ("A", "controller-dep", "nginx", [_copy("sudo apt-get install -y nginx")]),
    ("H", "controller-dep", "git", []),
    ("R", "runtime-root", "", [_copy("lhpc bootstrap")]),
    ("A", "operator", "", [_link("operator")]),
    ("A", "sources", "", [_link("install-stacks")]),
    ("A", "usb-rule-missing", "", [_link("hardware-usb")]),
    ("A", "usb-plugdev-absent", "", [_link("hardware-usb")]),
    ("A", "usb-access-absent", "", [_link("hardware-usb")]),
    ("B", "usb-rule-unknown", "", []),
    ("A", "firewall-reapply", "", [_copy("sudo lhpc firewall apply"), _link("firewall")]),
    ("A", "ap-firewall-gap", "", [_copy("lhpc firewall allow-ap"), _copy("sudo lhpc firewall apply")]),
    ("A", "gps-disabled", "", [_link("gps")]),
    ("B", "gpsd-down", "", [_copy("sudo systemctl status gpsd")]),
    ("C", "gpsd-no-receiver", "", [_copy("sudo gpsdctl add /dev/ttyACM0      # its path")]),
    ("A", "gps-legacy", "", []),
    ("A", "server-cert", "", [_copy("lhpc webserver tls-renew")]), ("B", "server-cert", "", []),
    ("A", "systemctl-user", "", [_copy("loginctl enable-linger op")]), ("H", "systemctl-user", "", []),
    ("A", "conflicts", "", [_copy("lhpc status")]), ("H", "conflicts", "", []),
]


@pytest.mark.parametrize("box, key, anchor, fixes", FIX_ROWS, ids=[f"{r[0]}-{r[1]}-{r[2]}" for r in FIX_ROWS])
def test_each_line_kind_offers_its_fixes(monkeypatch, tmp_path, box, key, anchor, fixes):
    """intended: a stack's `lhpc build|install|update` and the reissue / repair commands run (the repair asks first);
    other commands are copied; a missing setting links to its page."""
    assert _one(_doctor(monkeypatch, tmp_path, box)[1], key, anchor)["fixes"] == tuple(fixes)


MORE_ROWS = [
    ("A", "server-cert", "", ("    renew it: lhpc webserver tls-renew",)), ("B", "server-cert", "", ()),
    ("A", "systemctl-user", "", ("    for autostart at boot run: loginctl enable-linger op",)),
    ("H", "systemctl-user", "", ()),
    ("A", "conflicts", "", ("    `lhpc status` names them",)), ("H", "conflicts", "", ()),
    ("A", "char-device", "gpiochip0", ("    normal on a PC: only SPI radios on a Pi's GPIO header use it",)),
    ("H", "char-device", "gpiochip0", ()), ("A", "char-device", "spidev", ()),
]


@pytest.mark.parametrize("box, key, anchor, more", MORE_ROWS, ids=[f"{r[0]}-{r[1]}-{r[2]}" for r in MORE_ROWS])
def test_each_fault_names_its_next_step_under_its_line(monkeypatch, tmp_path, box, key, anchor, more):
    """intended: an expired server certificate, a silent user systemd, observed conflicts and a missing GPIO chip
    each say what to do (or what it means) on the line below; the healthy lines say nothing more."""
    assert _one(_doctor(monkeypatch, tmp_path, box)[1], key, anchor)["more"] == more


def test_a_missing_gpio_chip_on_a_pi_is_a_warning_with_the_hat_check(monkeypatch, tmp_path):
    svc = doctor_box(monkeypatch, tmp_path, "A")
    monkeypatch.setattr(platforms, "kernel_arch", lambda fs: "aarch64")
    f = _one(svc.doctor().data["findings"], "char-device", "gpiochip0")
    assert f["severity"] == "warn" and f["more"] == (
        "    the SPI radios on the GPIO header need it: check that the HAT is seated and `dtparam=spi=on` is in "
        "config.txt",)


def test_the_linger_line_falls_back_to_USER_when_the_user_is_unknown(monkeypatch, tmp_path):
    svc = doctor_box(monkeypatch, tmp_path, "A")

    def unknown():
        raise KeyError("getpwuid(): uid not found")
    monkeypatch.setattr(getpass, "getuser", unknown)
    f = _one(svc.doctor().data["findings"], "systemctl-user")
    assert f["more"] == ("    for autostart at boot run: loginctl enable-linger $USER",)
    assert f["fixes"] == (_copy("loginctl enable-linger $USER"),)


BUS_BLOCKED = CommandResult(1, "", "Failed to connect to user scope bus via local transport: No such file or directory")
USER_BUS = {"is-system-running": ("systemctl", "--user", "is-system-running"),
            "show": ("systemctl", "--user", "show", "-p", "Version")}


@pytest.mark.parametrize("managed, blocked, severity, more", [
    (True, ("is-system-running", "show"), "info", ()),              # the console's unit blocks the bus
    (False, ("is-system-running", "show"), "warn", ("    for autostart at boot run: loginctl enable-linger op",)),
    (True, ("is-system-running",), "warn", ("    for autostart at boot run: loginctl enable-linger op",))],
    ids=["managed-console", "shell", "managed-bus-answers"])
def test_a_user_bus_the_consoles_unit_blocks_is_not_a_linger_problem(monkeypatch, tmp_path, managed, blocked,
                                                                     severity, more):
    """intended: in a managed console that cannot reach the user bus doctor cannot check the user manager and says
    so, with no linger advice; the same failure in a shell, or one the bus probe contradicts, keeps the next step."""
    svc = doctor_box(monkeypatch, tmp_path, "H")
    for which, argv in USER_BUS.items():
        svc._system.runner.commands[argv] = BUS_BLOCKED if which in blocked else CommandResult(0, "Version=257\n", "")
    if managed:
        monkeypatch.setenv("INVOCATION_ID", "0123abcd")
    f = _one(svc.doctor().data["findings"], "systemctl-user")
    assert (f["severity"], f["more"]) == (severity, more)
    assert f["fixes"] == ((_copy("loginctl enable-linger op"),) if more else ())
    if not more:
        assert f["text"] == ("systemctl --user: not checked from the console (it cannot reach the user bus); "
                             "`lhpc doctor` in a shell checks it")


@pytest.mark.parametrize("box, key, printed", [
    ("B", "gpsd-down", "sudo systemctl status gpsd   # ON 192.0.2.5, not here"),
    ("C", "gpsd-no-receiver", "sudo gpsdctl add /dev/ttyACM0   # ON 192.0.2.5, not here")])
def test_a_remote_gpsds_fix_copies_the_printed_command(monkeypatch, tmp_path, box, key, printed):
    """intended: for a gpsd on another host the copied command is the printed one, with its "ON <host>" comment, so
    the operator does not run it on the wrong box."""
    svc = doctor_box(monkeypatch, tmp_path, box)
    real = svc.config
    monkeypatch.setattr(svc, "config", lambda *a, **k: dataclasses.replace(
        real(*a, **k), gps=GpsConfig(source="gpsd", host="192.0.2.5")))
    res = svc.doctor()
    f = _one(res.data.get("findings", []), key)
    assert f["more"][-1] == "      " + printed
    assert f["fixes"] == (_copy(printed),)


def test_a_stack_missing_only_gui_prerequisites_is_information(monkeypatch, tmp_path):
    """intended: GUI prerequisites are opt-in, so a stack missing only those is info (box B); one missing anything
    else is a warning (box A)."""
    assert _one(_doctor(monkeypatch, tmp_path / "b", "B")[1], "stack-deps")["severity"] == "info"
    assert _one(_doctor(monkeypatch, tmp_path / "a", "A")[1], "stack-deps")["severity"] == "warn"


def test_every_finding_stays_inside_the_model(monkeypatch, tmp_path):
    """intended: over the five boxes, every value is one of the model's sets, a fix runs exactly when it names an
    action, every line kind shows in some box, every USB text has a severity, only the four reasons are errors, and
    the data is JSON."""
    from lhpc.core import doctor_findings as m
    from lhpc.core import usb_flow
    usb_keys = {"usb-" + k.replace("_", "-") for k in usb_flow.DOCTOR_TEXTS}
    every = []
    for name in BOXES:
        res, findings = _doctor(monkeypatch, tmp_path / name, name)
        json.dumps(res.data)
        every += findings
    for f in every:
        assert f["severity"] in m.SEVERITIES and f["group"] in m.GROUPS, f
        assert f["key"] in NON_USB_KEYS | usb_keys, f
        for fix in f["fixes"]:
            assert fix["kind"] in m.FIX_KINDS, fix
            assert (fix["kind"] == "run") == bool(fix["action"]), fix
            assert not fix["action"] or fix["action"][0] in m.ACTIONS, fix
            assert fix["kind"] != "link" or fix["target"] in m.LINKS, fix
    assert NON_USB_KEYS <= {f["key"] for f in every}
    assert {f["key"] for f in every if f["severity"] == "err"} <= ERR_KEYS
    assert set(usb_flow.DOCTOR_TEXTS) == set(usb_flow.DOCTOR_SEVERITY)
    assert set(usb_flow.DOCTOR_SEVERITY.values()) <= set(m.SEVERITIES)


@pytest.mark.parametrize("lines, printed", [(1, True), (40, True), (41, False)])
def test_the_install_block_names_a_long_script_instead_of_printing_it(lines, printed):
    """intended: a command of up to 40 lines is printed whole; a longer script is one comment line saying its length and
    where to copy it."""
    from lhpc.core.doctor_findings import render
    script = "\n".join(f"step {n}" for n in range(1, lines + 1))
    head, *block = render([], [script, "sudo apt install -y nginx"])
    assert head == "Install the missing dependencies:" and block[-1] == "  sudo apt install -y nginx"
    if printed:
        assert "\n".join(block[:-1]) == "  " + script
    else:
        assert len(block) == 2 and "step" not in block[0]
        assert block[0].startswith("  # ") and f"{lines}-line" in block[0] and "Dependencies" in block[0]    # rule-10: a comment line, not a value
