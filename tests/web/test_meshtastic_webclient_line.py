"""Week item 12 (PLAN-WEBCLIENT-LINE-SELECTOR-v1, decided A in DEC-W19): the Meshtastic web client's line from the
console. The meshtastic stack's web-client row shows the installed client and a selector of the four lines in his
plain words (binary / stable / dev / manual); Switch opens the existing plan page (the exact version or why not, read only
then), and Confirm installs that line. Nothing is installed before Confirm. The meshtastic stack's refusal of a
source channel on a binary install names this control.
"""
from __future__ import annotations

from htmlq import parse

from lhpc.core import web_client
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ActionResult, ControllerService


def _console(web, tmp_path, *, line="", version=""):
    p = Paths(runtime_root=tmp_path)
    if version:
        (tmp_path / web_client.ROOT_REL).mkdir(parents=True, exist_ok=True)
        web_client.write_provenance(p, {"web_version": version, "selector": line, "meshtasticd": ""})
    svc = ControllerService(system=FakeSystem().system, paths=p)
    return web(service_factory=lambda: svc), svc


def _row(client):
    doc = parse(client.get("/stacks/meshtastic/body").get_data(as_text=True))
    assert doc.present("webclient-line"), "no web-client control in the meshtastic stack body"
    return doc, doc.within(doc.by_id("webclient-line"))


def test_r1_the_row_offers_the_four_lines_with_the_pin_and_the_current_line(web, tmp_path):
    """RED before: the row had only Build."""
    client, svc = _console(web, tmp_path, line="stable", version="2.7.1")
    _doc, row = _row(client)
    opts = row.find("option")
    pin = web_client.pin(web_client.component(svc))[0]
    assert [o["value"] for o in opts] == ["binary", "stable", "dev", "manual"]
    assert opts[0].text.split()[:2] == ["binary", pin]
    assert [o["value"] for o in opts if o.has_attr("selected")] == ["stable"]
    assert "2.7.1" in row.text and not any(o.has_attr("disabled") for o in opts)


def test_r2_without_a_binary_index_stable_and_dev_are_disabled_with_the_reason(web, tmp_path, monkeypatch):
    """RED before. (binary_spec is the box's declaration; stubbed so this box has none.)"""
    monkeypatch.setattr(ControllerService, "binary_spec", lambda self, sid: None)
    client, _svc = _console(web, tmp_path)
    _doc, row = _row(client)
    off = {o["value"]: o.text for o in row.find("option") if o.has_attr("disabled")}
    assert sorted(off) == ["dev", "stable"] and all("no binary index" in t for t in off.values())


def test_r3_switch_opens_the_plan_page_and_installs_nothing(web, csrf, tmp_path):
    """The plan page is for the line that Switch sent and offers no other; the list beside Switch does (r1)."""
    client, _svc = _console(web, tmp_path, line="binary", version="2.7.2")
    before = (tmp_path / web_client.PROVENANCE_REL).read_text()
    r = client.post("/action", data={"_csrf": csrf(client, "/stacks?open=meshtastic"), "op": "update",
                                     "target": "meshtastic-web", "source": "binary"})
    doc = parse(r.get_data(as_text=True))
    assert r.status_code == 200 and "Plan: install the known-working web client" in doc.text
    assert not doc.find("select", name="source") and [i["value"] for i in doc.find("input", name="source")] == ["binary"]
    assert (tmp_path / web_client.PROVENANCE_REL).read_text() == before


def test_an_update_of_the_web_client_that_names_no_line_shows_its_plan(web, csrf, tmp_path):
    client, _svc = _console(web, tmp_path, line="binary", version="2.7.2")
    r = client.post("/action", data={"_csrf": csrf(client, "/stacks?open=meshtastic"), "op": "update", "target": "meshtastic-web"})
    assert r.status_code == 200 and "Confirm: update" in " ".join(parse(r.get_data(as_text=True)).text.split())


def test_r4_control_confirm_installs_the_chosen_line(web, csrf, tmp_path, monkeypatch):
    """The confirmed POST reaches web_client.install with that line (the install itself: tests of web_client)."""
    calls = []

    def install(svc, selector_="", apply=False, expected=None):
        calls.append((selector_, apply))
        return ActionResult(True, f"Installed the web client ({selector_}).")
    monkeypatch.setattr(web_client, "install", install)
    client, _svc = _console(web, tmp_path, line="binary", version="2.7.2")
    r = client.post("/action", data={"_csrf": csrf(client, "/stacks?open=meshtastic"), "op": "update",
                                     "target": "meshtastic-web", "source": "dev", "confirmed": "yes"})
    assert r.status_code == 302 and calls == [("dev", True)]


def test_r5_control_without_csrf_nothing_happens(web, tmp_path):
    client, _svc = _console(web, tmp_path)
    assert client.post("/action", data={"op": "update", "target": "meshtastic-web", "source": "dev",
                                        "confirmed": "yes"}).status_code == 400


def test_r6_control_a_line_outside_the_three_is_refused_and_changes_nothing(web, csrf, tmp_path):
    client, _svc = _console(web, tmp_path, line="binary", version="2.7.2")
    before = (tmp_path / web_client.PROVENANCE_REL).read_text()
    r = client.post("/action", data={"_csrf": csrf(client, "/stacks?open=meshtastic"), "op": "update",
                                     "target": "meshtastic-web", "source": "pinned", "confirmed": "yes"},
                    follow_redirects=True)
    assert "no compiled lane" in r.get_data(as_text=True)
    assert (tmp_path / web_client.PROVENANCE_REL).read_text() == before


def test_r7_the_meshtastic_stacks_channel_refusal_names_the_web_client_control(web, csrf, tmp_path, monkeypatch):
    """RED before: the refusal named only a CLI install. (on_binary_channel stubbed: this box's stack is binary.)"""
    monkeypatch.setattr(ControllerService, "on_binary_channel", lambda self, sid: sid == "meshtastic")
    client, _svc = _console(web, tmp_path)
    r = client.post("/action", data={"_csrf": csrf(client, "/stacks?open=meshtastic"), "op": "update",
                                     "target": "meshtastic", "source": "dev", "confirmed": "yes"},
                    follow_redirects=True)
    said = parse(r.get_data(as_text=True)).text
    assert "Web client control" in said and all(line in said.partition("Web client control")[2].partition(")")[0]
                                                for line in ("binary", "stable", "dev", "manual"))


def test_r8_control_another_stack_has_no_web_client_control(web, tmp_path):
    client, _svc = _console(web, tmp_path)
    doc = parse(client.get("/stacks/kiss/body").get_data(as_text=True))
    assert doc.present("stack-install-kiss") and not doc.present("webclient-line")


def _fields(doc, form):
    return {i["name"]: i["value"] or "" for i in doc.within(form).find("input") if i["name"]}


def test_r9_the_web_clients_build_on_the_page_runs_the_cli_build(web, tmp_path, monkeypatch):
    """RED before: the page's Build of the web client (and a stale op=build POST) rendered a launcher of its
    steps, which fetched the pin over a recorded stable/dev line. The rendered form, then its confirm form."""
    import sys

    from lhpc.core import jobresult
    from lhpc.core.lifecycle import Lifecycle
    spawns = []

    def spawn_job(self, name, argv, cwd, env=None):
        spawns.append(list(argv))
        return None, None                          # "could not start": the argv is what we check
    monkeypatch.setattr(Lifecycle, "spawn_job", spawn_job)
    client, svc = _console(web, tmp_path, line="stable", version="2.7.1")
    doc = parse(client.get("/stacks?open=meshtastic").get_data(as_text=True))
    builds = [f for f in doc.find("form") if {("op", "build"), ("target", web_client.COMPONENT)}
              <= set(_fields(doc, f).items())]
    assert len(builds) == 1, len(builds)
    confirm = parse(client.post("/action", data=_fields(doc, builds[0])).get_data(as_text=True))
    forms = [f for f in confirm.find("form") if _fields(confirm, f).get("confirmed") == "yes"]
    assert len(forms) == 1, len(forms)
    client.post("/action", data=_fields(confirm, forms[0]))
    aid = jobresult.read_one(svc._paths, "build-meshtastic-web.log")["attempt_id"]
    assert spawns == [[sys.executable, "-m", "lhpc", "build", web_client.COMPONENT, "--yes",
                       "--web-result", "build-meshtastic-web.log", "--attempt-id", aid]]
