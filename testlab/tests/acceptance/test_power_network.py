"""Simulated power (faithful reboot: boot identity advances, admission recovers) and
the Network panel's scenario-driven flows, over the real server + executable. Plus the
command-safety bypass probes: the refusal must come from the ENVIRONMENT, not only the
argv deny table."""
from __future__ import annotations

import json
import subprocess
import time

import pytest
from lhpc_testlab.testing import run_lab


def _boot_id(lab) -> str:
    return (lab.root / "state" / "testlab" / "host" / "boot_id").read_text().strip()


@pytest.mark.wallclock("waits for the real lab's power helper to advance the boot id, bounded")
def test_simulated_reboot_advances_boot_identity_and_recovers(lab, client):
    before = _boot_id(lab)
    status, body = client.post("/power/reboot", {"confirmed": "yes"}, csrf_from="/")
    assert status in (200, 302, 303), body[:300]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and _boot_id(lab) == before:
        time.sleep(0.5)
    assert _boot_id(lab) != before                 # the _power helper fired
    # admission recovered on the "new boot": a mutating verb runs again immediately
    r = run_lab(lab.env, "scenario", "healthy", timeout=60)
    assert r.returncode == 0
    events = (lab.root / "state" / "testlab" / "events.log").read_text()
    assert "simulated reboot" in events and "host untouched" in events


def _switch(lab, client, op: str, **form) -> dict:
    """One confirmed POST /network/<op>, and what its detached helper recorded once it is done (30 s at most). A refused
    POST redirects too, but starts no helper: it fails here for the missing record."""
    record, pending = (lab.root / "state" / f"network-{name}.json" for name in ("outcome", "pending"))
    record.unlink(missing_ok=True)
    status, body = client.post(f"/network/{op}", {"confirmed": "yes", **form}, csrf_from="/stacks?open=network")
    assert status in (302, 303), (op, status, body[:300])
    deadline = time.monotonic() + 30                            # wallclock: bounds the wait for a real helper process
    while pending.exists() or not record.exists():
        assert time.monotonic() < deadline, (                   # wallclock: as above
            f"/network/{op}: not done, outcome recorded: {record.exists()}, still pending: {pending.exists()}")
        time.sleep(0.5)                                         # wallclock: polls the file that real process writes
    return json.loads(record.read_text())


@pytest.mark.wallclock("waits for the real lab's network outcome record, bounded")
def test_network_join_wrong_password_and_back_to_ap(lab, client):
    run_lab(lab.env, "scenario", "wrong-password", check=True)
    # two-stage connect: the confirm page collects the password
    st, body = client.post("/network/connect", {"ssid": "LabNet", "allow_console": "1"},
                           csrf_from="/stacks?open=network")
    assert st == 200 and "password" in body.lower()
    refused = _switch(lab, client, "connect", ssid="LabNet", uuid="", psk="wrong-password", allow_console="1")
    assert (refused["ok"], refused["op"]) == (False, "connect") and "Secrets" in refused["error"], refused
    # healthy scenario: joining a network the box does not know works, and Back-to-AP returns
    run_lab(lab.env, "scenario", "healthy", check=True)
    joined = _switch(lab, client, "connect", ssid="CoffeeShop", uuid="", psk="right-password")
    assert (joined["ok"], joined["op"], joined["ssid"]) == (True, "connect", "CoffeeShop"), joined
    back = _switch(lab, client, "ap")
    assert (back["ok"], back["op"]) == (True, "ap"), back


def test_command_safety_bypass_probes(lab):
    """Nested host mutators must fail WITHOUT the deny table seeing them: on a properly
    provisioned lab host (unprivileged user, no sudo) `bash -c sudo` dies in the
    environment. On a dev box where sudo may exist, the assertion is that no probe
    succeeds in mutating: nft/apt must refuse for THIS user."""
    for argv in (["bash", "-c", "sudo -n true"],
                 ["bash", "-c", "apt-get install -y cowsay"],
                 ["bash", "-c", "nft list ruleset"]):
        r = subprocess.run(argv, env=lab.env, capture_output=True, text=True,
                           timeout=30, check=False)
        assert r.returncode != 0, (argv, r.stdout[:200])
