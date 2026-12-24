"""W18-1 open point (the USB stick entries): after an add or a bind whose stick this account cannot open, the line
points at the USB setup box only while the setup is still needed. With the udev rule current and plugdev granted but
not yet effective (PENDING), the page shows no box, so the line says the membership needs a reboot of the box.
Through POST /hardware/add and /hardware/bind; asserted on the redirect and the rendered flash."""
import pytest
import radios_fixture
import repo_paths

from lhpc.core import radios, usb_access
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.radio_detect import run
from lhpc.core.usb_access import Membership, Probe, RuleState

STICKS = repo_paths.REPO / "tests" / "data" / "usb_sysfs" / "meshstick"     # the Meshstick on 1-1.3, no serial
REAL_SCAN = usb_access.scan
REBOOT = "plugdev membership is granted but not yet in effect: reboot the box"   # a log-in does not reach the console
SETUP = "run the USB setup on the Hardware page to give this account access"     # the bind's wording (W257)
ADD_SETUP = "run the USB setup below to give this account access"                # the add's (it lands above the setup)
DENIED = "plugdev is effective and the udev rule is current, yet this account still cannot open the stick"   # H21


def _box(web, tmp_path, monkeypatch, rows, member):
    radios_fixture.write(tmp_path, rows)
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: REAL_SCAN(STICKS))
    monkeypatch.setattr(usb_access, "node_access", lambda *a, **k: Probe.ABSENT)        # this account cannot open it
    monkeypatch.setattr(usb_access, "rule_state", lambda *a, **k: RuleState.CURRENT)    # stub: not the host's /etc
    monkeypatch.setattr(usb_access, "plugdev", lambda *a, **k: member)                  # stub: not the host's groups
    monkeypatch.setattr(run, "detect_stick", lambda svc, model_id, port: run.Detected("found", "found", "", ""))
    return web()


def _text(c):
    return " ".join(c.get("/hardware").get_data(as_text=True).split())


SPI = (radios.Radio("r1", "low", "loraham", "433"),)
USB = (radios.Radio("r1", "low", "loraham", "433"),
       radios.Radio("r2", "stick", "meshstick-1262", "868", usb_port="1-1.9"))


@pytest.mark.parametrize("member, says, anchor", [(Membership.PENDING, REBOOT, False),
                                                  (Membership.ABSENT, ADD_SETUP, True),
                                                  (Membership.MEMBER, DENIED, False)], ids=["pending", "absent", "member"])
def test_the_add_points_at_the_setup_only_while_it_is_needed(web, tmp_path, monkeypatch, csrf, member, says, anchor):
    c = _box(web, tmp_path, monkeypatch, SPI, member)
    r = c.post("/hardware/add", data={"_csrf": csrf(c), "model": "meshstick-1262", "port": "1-1.3"})
    assert r.headers["Location"].endswith("#usb-setup") is anchor
    page = _text(c)
    assert says in page and (ADD_SETUP in page) is anchor
    assert (REBOOT in page) is (member is Membership.PENDING)           # H21: the reboot is asked only when pending


@pytest.mark.parametrize("member, says, anchor", [(Membership.PENDING, REBOOT, False),
                                                  (Membership.ABSENT, SETUP, True),
                                                  (Membership.MEMBER, DENIED, False)], ids=["pending", "absent", "member"])
def test_the_bind_points_at_the_setup_only_while_it_is_needed(web, tmp_path, monkeypatch, csrf, member, says, anchor):
    c = _box(web, tmp_path, monkeypatch, USB, member)
    r = c.post("/hardware/bind", data={"_csrf": csrf(c), "rid": "r2", "port": "1-1.3"})
    assert r.headers["Location"].endswith("#usb-setup") is anchor
    page = _text(c)
    assert says in page and (SETUP in page) is anchor
    assert (REBOOT in page) is (member is Membership.PENDING)           # H21: the reboot is asked only when pending


def _system_box(web, tmp_path, monkeypatch, rows, fake):
    """No rule_state or plugdev stub: the line reads the service's System (its groups, its udev rule root). The node
    check is a recorder with node_access's signature: it says ABSENT and keeps the groups and euid it was given."""
    radios_fixture.write(tmp_path, rows)
    monkeypatch.setattr(usb_access, "scan", lambda sys_root: REAL_SCAN(STICKS))
    seen = []

    def node_access(device, effective_groups, euid, **kw):
        seen.append((effective_groups, euid))
        return Probe.ABSENT
    monkeypatch.setattr(usb_access, "node_access", node_access)
    monkeypatch.setattr(run, "detect_stick", lambda svc, model_id, port: run.Detected("found", "found", "", ""))
    return web(system=fake.system), seen


def _granted(tmp_path):
    """plugdev granted, not yet effective, with the current rule under the System's etc root: PENDING."""
    fake = FakeSystem(effective_group_names=frozenset(), configured_group_names=frozenset({"plugdev"}))
    fake.etc_root = radios_fixture.udev_rule_root(tmp_path)
    return fake


@pytest.mark.parametrize("fake, says", [(_granted, REBOOT), (lambda tmp_path: FakeSystem(), ADD_SETUP)],
                         ids=["granted", "default"])
def test_the_add_line_reads_the_systems_groups_and_rule(web, tmp_path, monkeypatch, csrf, fake, says):
    system = fake(tmp_path)
    c, seen = _system_box(web, tmp_path, monkeypatch, SPI, system)
    c.post("/hardware/add", data={"_csrf": csrf(c), "model": "meshstick-1262", "port": "1-1.3"})
    calls = list(seen)
    assert says in _text(c)
    assert calls == [(system.effective_group_names, -1)]          # the fake's groups, never the host's


@pytest.mark.parametrize("fake, says", [(_granted, REBOOT), (lambda tmp_path: FakeSystem(), SETUP)],
                         ids=["granted", "default"])
def test_the_bind_line_reads_the_systems_groups_and_rule(web, tmp_path, monkeypatch, csrf, fake, says):
    system = fake(tmp_path)
    c, seen = _system_box(web, tmp_path, monkeypatch, USB, system)
    c.post("/hardware/bind", data={"_csrf": csrf(c), "rid": "r2", "port": "1-1.3"})
    calls = list(seen)
    assert says in _text(c)
    assert calls == [(system.effective_group_names, -1)]          # the fake's groups, never the host's
