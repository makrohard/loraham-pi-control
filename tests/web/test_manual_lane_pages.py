"""The lane Manual on the pages: the pins beside the addresses under Install › Repositories, and the lane list at the
button. What an install or update then does is held in tests/install/test_lanes.py."""
from __future__ import annotations

import tomllib

import pytest
from htmlq import parse

from lhpc.core import manual_pin

SHA, OTHER = "1" * 40, "2" * 40


def _repos(client, sid):
    """The form under Repositories of `sid`: {field: value}, and its text."""
    doc = parse(client.get(f"/stacks/{sid}/menu/stack-install-{sid}--repositories").get_data(as_text=True))
    form = doc.within(next(f for f in doc.find("form") if f["action"] == f"/stacks/{sid}/remotes"))
    return {i["name"]: i["value"] for i in form.find("input") if i["name"].startswith(("remote_", "pin_"))}, form


def _save(client, csrf, sid, **fields):
    return client.post(f"/stacks/{sid}/remotes", data={"_csrf": csrf(client), **fields}, follow_redirects=True).get_data(as_text=True)


@pytest.fixture
def looked_up(monkeypatch):
    """The lookup of a pin without the network: every commit but OTHER is there. Collects what it was asked."""
    asked = []
    monkeypatch.setattr(manual_pin, "lookup", lambda run, paths, remote, sha: (
        asked.append((remote, sha)), f"{remote} has no commit {sha[:9]}" if sha == OTHER else "")[1])
    return asked


@pytest.mark.parametrize("sid, rows", [
    ("daemon", {"loraham-daemon", "radiolib", "libch341"}), ("kiss", {"loraham-kiss-tnc"}),
    ("meshcom", {"meshcom-bridge", "meshcom-gps-relay", "meshcom-firmware"})])
def test_repositories_has_one_address_and_one_pin_per_repository(web, sid, rows):
    fields, form = _repos(web(), sid)
    assert set(fields) == {f"{field}_{part}" for field in ("remote", "pin") for part in rows}
    assert all(not value for name, value in fields.items() if name.startswith("pin_"))
    shared = [th.text for th in form.find("th") if "one repository, one pin" in th.text]
    assert len(shared) == (sid != "daemon"), shared                            # the daemon's page names its own parts only


@pytest.mark.parametrize("sid, part", [("reticulum", "meshchat"), ("meshcore", "meshcore-webui")])
def test_the_pin_of_a_program_with_a_ready_made_page_says_so(web, sid, part):
    _fields, form = _repos(web(), sid)
    said = [form.within(tr) for tr in form.find("tr") if "The page itself stays LHPC" in tr.text]
    assert len(said) == 1 and said[0].find("input", name=f"pin_{part}")


def test_a_pin_saved_on_the_page_counts_for_its_repository_and_a_blank_clears_it(web, csrf, tmp_path, looked_up):
    client, local = web(), tmp_path / "config" / "local.toml"
    _save(client, csrf, "daemon", **{"pin_loraham-daemon": SHA})
    assert tomllib.loads(local.read_text())["pins"] == {"loraham-daemon": SHA, "loraham-chat": SHA}
    assert _repos(client, "chat")[0]["pin_loraham-chat"] == SHA and len(looked_up) == 1
    page = _repos(client, "daemon")[0]
    _save(client, csrf, "daemon", **page)                                      # nothing changed: nothing is asked again
    assert len(looked_up) == 1 and _repos(client, "daemon")[0] == page
    _save(client, csrf, "chat", **{"pin_loraham-chat": ""})
    assert "pins" not in tomllib.loads(local.read_text()) or not tomllib.loads(local.read_text())["pins"]


@pytest.mark.parametrize("pin, why", [(OTHER, "has no commit 222222222"), ("main", "main"), ("1234567", "1234567")])
def test_a_pin_that_is_refused_saves_nothing_and_says_why(web, csrf, tmp_path, looked_up, pin, why):
    client, local = web(), tmp_path / "config" / "local.toml"
    before = local.read_text() if local.exists() else None
    page = _save(client, csrf, "daemon", pin_radiolib=pin, remote_libch341="https://github.com/me/fork")
    assert why in page and (local.read_text() if local.exists() else None) == before
