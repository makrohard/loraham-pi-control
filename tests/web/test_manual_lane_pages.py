"""The lane Manual on the pages: the pins beside the addresses under Install › Repositories, and the lane list at the
button. What an install or update then does is held in tests/install/test_lanes.py."""
from __future__ import annotations

import tomllib

import pytest
from htmlq import parse

from lhpc.core import manual_pin, version_pin
from lhpc.core.services import ControllerService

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
    shared = [th.text for th in form.find("th") if form.within(th).find("small")]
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


def test_a_save_leaves_the_address_that_another_app_got_earlier(web, csrf, tmp_path, looked_up):
    client, local, fork = web(), tmp_path / "config" / "local.toml", "https://github.com/me/daemon-fork"

    def saved():
        return tomllib.loads(local.read_text()).get("remotes", {})
    local.parent.mkdir(exist_ok=True)
    local.write_text(f'[remotes]\nloraham-daemon = "{fork}"\n')                 # before one repository had one address
    page = _repos(client, "chat")[0]
    _save(client, csrf, "chat", **page)
    assert saved() == {"loraham-daemon": fork}
    _save(client, csrf, "chat", **{**page, "pin_loraham-chat": SHA})
    assert saved() == {"loraham-daemon": fork} and {url for url, _ in looked_up} == {fork, page["remote_loraham-chat"]}
    _save(client, csrf, "chat", **{"remote_loraham-chat": "https://github.com/me/two"})        # an address counts for both
    assert set(saved().values()) == {"https://github.com/me/two"} and len(saved()) == 2
    _save(client, csrf, "daemon", **{**_repos(client, "daemon")[0], "remote_loraham-daemon": ""})
    assert saved() == {}


def test_two_addresses_in_one_row_are_shown_and_a_save_makes_them_one(web, csrf, tmp_path, looked_up):
    client, local = web(), tmp_path / "config" / "local.toml"
    one, two = "https://github.com/me/one", "https://github.com/me/two"
    local.parent.mkdir(exist_ok=True)
    local.write_text(f'[remotes]\nloraham-kiss-tnc = "{one}"\nloraham-kiss-serial = "{two}"\nloraham-daemon = "{two}"\n')      # by hand
    page, form = _repos(client, "kiss")
    assert page["remote_loraham-kiss-tnc"] == one and two in form.find("table")[0].text
    _save(client, csrf, "kiss", **page)
    assert tomllib.loads(local.read_text())["remotes"] == {"loraham-kiss-tnc": one, "loraham-kiss-serial": one, "loraham-daemon": two}
    assert two not in _repos(client, "kiss")[1].find("table")[0].text


@pytest.mark.parametrize("pin, why", [(OTHER, "has no commit 222222222"), ("main", "full commit sha"), ("1234567", "full commit sha")])
def test_a_pin_that_is_refused_saves_nothing_and_says_why(web, csrf, tmp_path, looked_up, pin, why):
    client, local = web(), tmp_path / "config" / "local.toml"
    before = local.read_text() if local.exists() else None
    page = parse(_save(client, csrf, "daemon", pin_radiolib=pin, remote_libch341="https://github.com/me/fork"))
    [said] = page.find("p", class_="flash")
    assert why in said.text and (local.read_text() if local.exists() else None) == before


def _lane_lists(client, sid):
    """Every lane list on the page of `sid`: {part: [(value, class, chosen)]}."""
    doc = parse(client.get(f"/stacks/{sid}/menu/stackrow-{sid}").get_data(as_text=True))
    assert doc.by_id(f"stackrow-{sid}") is not None                             # a row without a list is there itself
    out = {}
    for sel in doc.find("select", name="source"):
        out[sel["aria-label"].removeprefix("Lane for ")] = [
            (o["value"], o["class"] or "", o.has_attr("selected")) for o in doc.within(sel).find("option")]
    return out


def _pin(tmp_path, **pins):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text("[pins]\n" + "".join(f'{k.replace("_", "-")} = "{v}"\n' for k, v in pins.items()))


def test_every_list_names_and_colours_the_lane_manual_by_its_own_pins(web, tmp_path):
    client = web()
    marks = {part: opts[-1][:2] for part, opts in _lane_lists(client, "meshcom").items()}
    assert set(marks.values()) == {("manual", "lane-empty")}, marks
    assert {"meshcom", "meshcom-bridge"} <= marks.keys() and "meshcom-firmware" not in marks     # built with the QEMU node
    _pin(tmp_path, meshcom_bridge=SHA)
    now = {part: opts[-1][1] for part, opts in _lane_lists(client, "meshcom").items()}
    assert now == {part: "lane-set" if part in ("meshcom", "meshcom-bridge") else "lane-empty" for part in marks}


def test_auto_install_names_and_colours_manual_too(web, tmp_path):
    _pin(tmp_path, meshcom_bridge=SHA)
    doc = parse(web().get("/auto-install").get_data(as_text=True))
    said = {sel["name"]: [(o["class"], o.text.strip()) for o in doc.within(sel).find("option", value="manual")]
            for sel in doc.find("select", class_="ai-version")}
    assert said["version:meshcom"] == [("lane-set", "Manual (pin set)")]
    assert said["version:daemon"] == [("lane-empty", "Manual (empty)")]


def test_a_part_in_the_binary_offers_only_manual(web, monkeypatch):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: sid == "meshcom")
    lists = _lane_lists(web(installed=("meshcom",)), "meshcom")
    assert lists["meshcom-bridge"] == lists["meshcom-gps-relay"] == [("manual", "lane-empty", True)]    # one in its folder too
    assert [(v, on) for v, _, on in lists["meshcom"] if on or v == "binary"] == [("binary", True)]


def test_an_app_on_a_binary_that_is_no_longer_offered_starts_as_installed(web, monkeypatch):
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "")
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: sid == "meshcom")
    lists = _lane_lists(web(installed=("meshcom",)), "meshcom")
    assert [v for v, _, on in lists["meshcom"] if on] == [""] and "binary" not in [v for v, _, _ in lists["meshcom"]]


# --- the parts whose pin is a version number ---

@pytest.fixture
def numbers(monkeypatch):
    """The lookup of a version number without the network: every one but 9.9.9 is there. Collects what it was asked."""
    asked = []
    monkeypatch.setattr(version_pin, "lookup", lambda run, cid, number: (
        asked.append((cid, number)), (f"version {number} is not there", "") if number == "9.9.9" else ("", "a" * 64))[1])
    return asked


@pytest.mark.parametrize("sid, parts, address", [
    ("graywolf", ["graywolf"], False), ("meshtastic", ["meshtastic-web", "meshtastic-cli"], False), ("reticulum", ["sideband"], True)])
def test_repositories_asks_for_a_version_number_where_the_part_is_a_release(web, csrf, tmp_path, numbers, sid, parts, address):
    client, local = web(), tmp_path / "config" / "local.toml"
    fields, form = _repos(client, sid)
    labels = {i["name"]: i["aria-label"] for i in form.find("input") if i["name"].startswith("pin_")}
    assert {name for name, label in labels.items() if "(version number)" in label} == {f"pin_{p}" for p in parts}
    assert all((f"remote_{p}" in fields) == address for p in parts)
    _save(client, csrf, sid, **{**fields, **{f"pin_{p}": "v1.2.3" for p in parts}})
    assert tomllib.loads(local.read_text())["pins"] == dict.fromkeys(parts, "1.2.3") and len(numbers) == len(parts)
    page = _repos(client, sid)[0]
    assert all(page[f"pin_{p}"] == "1.2.3" for p in parts)
    _save(client, csrf, sid, **page)
    assert len(numbers) == len(parts)                                          # nothing changed: nothing is asked again
    before = local.read_text()
    assert "version 9.9.9 is not there" in _save(client, csrf, sid, **{**page, f"pin_{parts[0]}": "9.9.9"})
    assert local.read_text() == before


@pytest.mark.parametrize("sid, part", [("graywolf", "graywolf"), ("meshtastic", "meshtastic-web"), ("reticulum", "sideband")])
def test_the_list_says_that_a_version_number_is_set(web, tmp_path, sid, part):
    client = web()
    assert _lane_lists(client, sid)[sid][-1][:2] == ("manual", "lane-empty")
    _pin(tmp_path, **{part.replace("-", "_"): "1.2.3"})
    assert _lane_lists(client, sid)[sid][-1][:2] == ("manual", "lane-set")


def _on_manual(monkeypatch, *parts):
    monkeypatch.setattr(version_pin, "in_effect", lambda paths: {p: {"version": "", "sha256": ""} for p in parts})


def test_an_app_with_only_its_web_client_on_manual_starts_as_installed(web, monkeypatch):
    """Else a plain click on Update would take the web client back."""
    client = web(installed=("meshtastic",))
    assert [v for v, _, on in _lane_lists(client, "meshtastic")["meshtastic"] if on] == ["pinned"]
    _on_manual(monkeypatch, "meshtastic-web")
    assert [v for v, _, on in _lane_lists(client, "meshtastic")["meshtastic"] if on] == [""]


@pytest.mark.parametrize("installed, manual, pin, offered, start", [
    ("", False, "", ["binary", "manual"], "binary"), ("0.0.1", False, "", ["binary", "manual"], "binary"),
    ("1.0.0", False, "", [], ""), ("999.0.0", False, "", [], ""),                      # Manual without a pin is Known working too
    ("1.0.0", False, "2.0.0", ["manual"], "manual"), ("999.0.0", False, "2.0.0", ["manual"], "manual"),
    ("999.0.0", True, "", ["binary", "manual"], "manual")])
def test_graywolf_offers_known_working_and_manual(web, tmp_path, monkeypatch, installed, manual, pin, offered, start):
    _pin(tmp_path, graywolf=pin)
    known = {"pinned": "1.0.0", "installed": installed, "has_update": installed == "0.0.1"}
    monkeypatch.setattr(ControllerService, "fetched_version_state", lambda self, sid: known if sid == "graywolf" else {})
    if manual:
        _on_manual(monkeypatch, "graywolf")
    options = _lane_lists(web(), "graywolf").get("graywolf", [])
    assert [v for v, _, _ in options] == offered and [v for v, _, on in options if on] == [start] * bool(offered)


@pytest.mark.parametrize("manual", [False, True])
def test_graywolfs_button_for_the_newest_release_says_that_it_leaves_manual(web, monkeypatch, manual):
    state = {"pinned": "1.0.0", "installed": "1.0.0", "has_update": False, **({"manual": "your pin"} if manual else {})}
    monkeypatch.setattr(ControllerService, "fetched_version_state", lambda self, sid: state if sid == "graywolf" else {})
    monkeypatch.setattr(ControllerService, "graywolf_upstream_state", lambda self, sid, **k: {
        "latest": "2.0.0", "installed": "1.0.0", "ahead": True, "checked_at": 1, "error": ""} if sid == "graywolf" else {})
    monkeypatch.setattr(ControllerService, "fetched_artifacts_present", lambda self, sid: sid == "graywolf")
    page = parse(web().get("/stacks/graywolf/menu/stack-install-graywolf--actions").get_data(as_text=True))
    [form] = map(page.within, page.find("form", action="/graywolf/upstream-update/graywolf"))
    assert "2.0.0" in form.find("button")[0].text and len(form.find("span", class_="muted")) == manual
