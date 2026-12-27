"""The daemon's "Daemon radio parameters" page shows the values the radio uses now; Apply live sends what was changed on it and
saves nothing; a page that is out of date changes nothing. Through the console's routes, against a daemon that keeps its values."""
import contextlib

import pytest
import radios_fixture
from daemon_page_fixture import LIVE, PATH, Box, LiveDaemon, page, runs
from htmlq import parse

from lhpc.core import radio_start, radios
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService

ROW = (("BW", "125.0"), ("FREQ", "869.525"), ("SF", "12"))
STALE = "changed after this page was opened"
NO_VALUES = "The radio does not report its values."


@pytest.fixture
def box(web, tmp_path, csrf, monkeypatch):
    radios_fixture.write(tmp_path, (radios.Radio("r5", "high", "uputronics", "868", ce="ce1", dp=ROW),))
    daemon, on = LiveDaemon(radios={"r5": dict(LIVE)}), {"r5": "meshcore"}
    runs(monkeypatch, on)
    c = web(system=daemon.system)
    return Box(c, csrf(c, "/stacks?dp=daemon"), daemon, on, tmp_path)


def test_the_page_shows_the_live_values_and_apply_live_sends_only_the_change(box):
    doc = page(box.c, "r5")
    assert [doc.field_default(f"dp_{n}") for n in ("FREQ", "BW", "SF", "POWER")] == ["869.618", "62.5", "8", "14"]
    assert not box.button("Apply live").has_attr("disabled")
    text, classes = box.post("/apply", box.form(CADWAIT="1400"))
    assert box.daemon.sets == [("r5", "CADWAIT=1400")]
    assert "applied 1/1" in text and "depnote-ok" in classes and box.row == dict(ROW)


def test_save_stores_only_the_change(box):
    box.post("", box.form(CADWAIT="1400"))
    assert box.row == {**dict(ROW), "CADWAIT": "1400"} and box.daemon.sets == []


@pytest.mark.parametrize("live, name, shown", [
    ({"BW": "125"}, "BW", "125.0"),                                 # the choice's spelling
    ({"FREQ": "869.5250"}, "FREQ", "869.525"),                      # the saved value's
    ({"SYNC": "18"}, "SYNC", "0x12"),                               # the default's
    ({"BW": "200"}, "BW", "200"),                                   # no choice: shown, so the drop-down never posts another one
    ({"MODE": "FSK", "SF": "-"}, "SF", "12"),                       # FSK has no SF: the saved value
    ({"MODE": "FSK", "SF": "?"}, "SF", "12"),
])
def test_a_live_value_is_shown_in_the_forms_spelling(box, live, name, shown):
    box.live.update(live)
    assert page(box.c, "r5").field_default(f"dp_{name}") == shown
    assert box.post("/apply", box.form())[0] == "Apply live: Nothing to apply: change a value first."


@pytest.mark.parametrize("stack, says", [
    ("meshcore", ("MeshCore puts its own POWER back", "connects to the radio again", "Save MeshCore")),
    ("reticulum", ("Reticulum puts its own POWER back", "USB replug", "Save Reticulum")),
    ("meshtastic", ("Meshtastic puts its own POWER back", "USB replug", "region's limit")),
    ("meshcom", ("MeshCom puts its own POWER back", "connects to the radio again", "stop MeshCom")),
    ("kiss", ("KISS puts its own POWER back", "reconnect")), ("voice", ()), ("", ())])
def test_the_page_says_when_the_stack_that_runs_puts_its_own_power_back(box, stack, says):
    if stack == "meshtastic":                                            # on the daemon only with that backend
        radios_fixture.reticulum_backend(box.root, ["r5"], "daemon", sid=stack)
    if stack in ("meshcom", "voice"):                                    # 433 programs
        radios_fixture.write(box.root, (radios.Radio("r5", "one", "uputronics", "433", ce="ce1"),))
    box.on["r5"] = stack
    doc = parse(box.c.get("/stacks?dp=daemon&radio=r5").get_data(as_text=True))
    hint = doc.within(doc.by_id("stack-daemon-params-daemon")).find("p", class_="muted")[0].text
    assert "change the radio at once and save nothing" in hint
    assert all(part in hint for part in says) and ("puts its own POWER back" in hint) == bool(says)


def test_the_page_names_the_rows_that_show_a_saved_value(box):
    def said():
        return " ".join(box.c.get("/stacks?dp=daemon&radio=r5").get_data(as_text=True).split())
    assert "It reports none for" not in said()
    box.live.update(MODE="FSK", SF="-", CR="?")
    assert "The values this radio uses now. It reports none for SF, CR; these show the saved values." in said()


@pytest.mark.parametrize("broken", [{"reports": False}, {"state": "FAILED"}, {"radio_state": "UNPLUGGED"}],
                         ids=["before 1.5.0", "not READY", "unplugged after STATUS"])
@pytest.mark.parametrize("stack, own_page", [("", ""), ("kiss", " KISS's saved values can be changed on KISS's own page.")])
def test_without_live_values_apply_is_refused_and_save_too_while_a_stack_runs(box, broken, stack, own_page):
    for name, value in broken.items():
        setattr(box.daemon, name, value)
    box.on["r5"] = stack
    assert page(box.c, "r5").field_default("dp_FREQ") == "869.525"
    assert "The saved values; the radio does not report its own." in " ".join(box.c.get("/stacks?dp=daemon&radio=r5").get_data(as_text=True).split())
    assert box.button("Apply live")["title"] == NO_VALUES + own_page and box.button("Apply live").has_attr("disabled")
    assert box.button("Save (global)").has_attr("disabled") is bool(stack)
    assert not box.button("Daemon defaults").has_attr("disabled")
    assert box.post("/apply", box.form(CADWAIT="1400"))[0] == "Apply live: " + NO_VALUES + own_page
    text, _classes = box.post("", box.form(CADWAIT="1400"))
    assert box.daemon.sets == [] and box.row == (dict(ROW) if stack else {**dict(ROW), "CADWAIT": "1400"}), text


def test_a_radio_that_stopped_reporting_is_refused_also_when_the_saved_values_are_the_shown_ones(box):
    box.live.update(FREQ="869.525", BW="125", SF="12", CR="5", PREAMBLE="8", LDRO="AUTO", POWER="17")
    fields = box.form(CADWAIT="1400")
    box.daemon.reports = False
    assert NO_VALUES in box.post("/apply", fields)[0] and box.daemon.sets == []


def test_the_same_value_in_another_spelling_is_not_stale(box):
    box.live["FREQ"] = "868.1"
    fields = box.form(CADWAIT="1400")
    box.live["FREQ"] = "868.100"
    box.post("/apply", fields)
    assert box.daemon.sets == [("r5", "CADWAIT=1400")]


def test_another_pages_apply_makes_this_page_stale(box):
    first, second = box.form(FREQ="868.100"), box.form(CADWAIT="1400")
    box.post("/apply", first)
    for action in ("/apply", ""):
        assert STALE in box.post(action, second)[0]
    assert box.daemon.sets == [("r5", "FREQ=868.100")] and box.row == dict(ROW)


@pytest.mark.parametrize("before, after", [("", "meshcore"), ("meshcore", ""), ("kiss", "meshcore")])
@pytest.mark.parametrize("action", ["", "/apply", "/reset"])
def test_a_stack_started_or_stopped_after_the_page_makes_it_stale(box, before, after, action):
    box.on["r5"] = before
    fields = box.form(CADWAIT="1400")
    box.on["r5"] = after
    text, classes = box.post(action, fields)
    assert STALE in text and "depnote-warn" in classes
    assert box.daemon.sets == [] and box.row == dict(ROW)


@pytest.mark.parametrize("missing", ["shown_FREQ", "dp_FREQ"])       # a field left out is not an empty one, which clears
@pytest.mark.parametrize("action", ["", "/apply"])
def test_a_form_without_one_of_its_fields_is_stale(box, action, missing):
    fields = box.form(CADWAIT="1400")
    del fields[missing]
    assert STALE in box.post(action, fields)[0] and box.daemon.sets == [] and box.row == dict(ROW)


@pytest.mark.parametrize("action", ["", "/apply", "/reset"])
def test_a_form_that_does_not_say_what_it_showed_is_stale(box, action):
    box.on["r5"] = ""
    fields = {k: v for k, v in box.form(CADWAIT="1400").items() if not k.startswith("shown_")}
    assert STALE in box.post(action, fields)[0] and box.daemon.sets == [] and box.row == dict(ROW)


def test_reset_acts_while_only_the_values_changed(box):
    fields = box.form()
    box.live["CADWAIT"] = "900"
    box.post("/reset", fields)
    assert box.row == {} and box.daemon.sets == []


@pytest.mark.parametrize("action", ["", "/apply", "/reset"])
def test_the_page_is_compared_under_the_radios_claim(box, monkeypatch, action):
    # the other stack takes the radio after the click and before the claim
    real, fields = ControllerService._keys_guard, box.form(CADWAIT="1400")

    @contextlib.contextmanager
    def guard(self, op, target, keys):
        if any(k.startswith("claim.") for k in keys):
            box.on["r5"] = "kiss"
        with real(self, op, target, keys):
            yield
    monkeypatch.setattr(ControllerService, "_keys_guard", guard)
    assert STALE in box.post(action, fields)[0] and box.daemon.sets == [] and box.row == dict(ROW)


def test_a_save_writes_with_the_claim_given_back(box, monkeypatch):
    real, held = radio_start.set_row_dp, []

    def write(svc, *a, **k):
        held.append({key for key, n in svc._held_counts().items() if n and key.startswith("claim.")})
        return real(svc, *a, **k)
    monkeypatch.setattr(radio_start, "set_row_dp", write)
    box.post("", box.form(CADWAIT="1400"))
    assert held == [set()] and box.row["CADWAIT"] == "1400"


def test_an_invalid_value_sends_nothing(box):
    text, classes = box.post("/apply", box.form(CADWAIT="1400", FREQ="12"))
    assert "FREQ" in text and "depnote-warn" in classes and box.daemon.sets == []


@pytest.mark.parametrize("more, sets", [({}, []), ({"CADWAIT": "1400"}, [("r5", "CADWAIT=1400")])])
def test_power_while_kiss_runs_is_neither_sent_nor_saved(box, more, sets):
    box.on["r5"] = "kiss"
    text, classes = box.post("/apply", box.form(POWER="10", **more))
    line = ("POWER: not sent or saved. KISS sets its own POWER at startup. Re-enter the desired value and press Save KISS for "
            "the next start.")
    assert text.count(line) == 1 and "depnote-warn" in classes and box.daemon.sets == sets and box.row == dict(ROW)


@pytest.mark.parametrize("stack, change, ok, applied", [("meshcore", {"CADWAIT": "1400"}, True, ["CADWAIT"]),
                                                        ("kiss", {"POWER": "10"}, False, [])])
def test_the_result_of_the_pages_apply_says_what_was_sent_and_that_nothing_was_saved(box, stack, change, ok, applied):
    box.on["r5"] = stack
    svc = ControllerService(system=box.daemon.system, paths=Paths(runtime_root=box.root))
    view = svc.daemon_params_view("daemon", rid="r5")
    shown = {"stack": view["running"], "values": {r["name"]: r["value"] for r in view["rows"]}, "applied": {}}
    sent = svc.apply_daemon_params("daemon", rid="r5", values={**shown["values"], **change}, shown=shown)
    assert (sent.ok, sent.data["applied"], sent.data["persisted"]) == (ok, applied, False)
    assert svc.apply_daemon_params("daemon", rid="r5").data["persisted"] is True


def test_a_stale_form_of_the_pages_own_address_returns_to_it(box):
    url = "/stacks/daemon/menu/stack-daemon-params-daemon?radio=r5"
    doc = parse(box.c.get(url).get_data(as_text=True))
    (f,) = doc.find("form", action=PATH)
    ret = doc.within(f).field_default("return")
    fields = {**box.form(CADWAIT="1400"), "return": ret, "_slot": next(b["value"] for b in doc.within(f).find("button"))}
    box.live["FREQ"] = "868.100"                       # its shown_FREQ is another one now
    r = box.c.post(PATH, data={**fields, "_csrf": box.token})
    assert r.headers["Location"].partition("#")[0] == ret and STALE in box.c.get(ret).get_data(as_text=True)
    assert box.row == dict(ROW)
