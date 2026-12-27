"""The Apply beside each row of the daemon's "Daemon radio parameters" page: that row's value goes to the radio at once, nothing
is saved, and the result says what the daemon answered. Through the console's routes, against a daemon that keeps its values."""
import pytest
import radios_fixture
from daemon_page_fixture import LIVE, PATH, Box, LiveDaemon, page, runs
from htmlq import parse

from lhpc.core import daemon_params, radios
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService

ROW = (("CADWAIT", "900"),)
LEVEL = "/stacks/daemon/menu/stack-daemon-params-daemon?radio=r5"


@pytest.fixture
def box(web, tmp_path, csrf, monkeypatch):
    radios_fixture.write(tmp_path, (radios.Radio("r5", "one", "uputronics", "868", ce="ce1", dp=ROW),))
    daemon = LiveDaemon(radios={"r5": dict(LIVE)})
    runs(monkeypatch, on := {"r5": "meshcore"})
    c = web(system=daemon.system)
    return Box(c, csrf(c, "/stacks?dp=daemon"), daemon, on, tmp_path)


def _refuses(monkeypatch, name):
    real = LiveDaemon.request
    monkeypatch.setattr(LiveDaemon, "request", lambda self, path, payload, *a: (
        b"ERR BUSY\n" if payload.startswith(f"SET {name}".encode()) else real(self, path, payload, *a)))


def _on_the_daemon(box, stack):
    """`stack` runs on r5, through its daemon."""
    if stack == "meshtastic":                                            # only with that backend
        radios_fixture.reticulum_backend(box.root, ["r5"], "daemon", sid=stack)
    if stack in ("chat", "meshcom"):                                     # 433 programs
        radios_fixture.write(box.root, (radios.Radio("r5", "one", "uputronics", "433", ce="ce1", dp=ROW),))
    box.on["r5"] = stack


def test_it_sends_that_value_alone_and_saves_nothing(box):
    box.on["r5"] = ""                                                    # no stack adds a line of its own
    text, classes = box.apply_one("SF", box.form(SF="9", CADWAIT="1400"))
    assert box.daemon.sets == [("r5", "SF=9")] and box.row == dict(ROW)
    assert text == "SET SF=9: applied (confirmed)." and "depnote-ok" in classes


def test_a_value_that_was_not_changed_is_sent_too(box):
    box.apply_one("SF", box.form())
    assert box.daemon.sets == [("r5", "SF=8")]


def test_what_it_applied_is_saved_by_the_next_save(box):
    box.apply_one("CADRSSI", box.form(CADRSSI="-80"))
    box.post("", box.again())
    assert box.row == {**dict(ROW), "CADRSSI": "-80"}


def test_it_keeps_the_marks_of_the_values_applied_before(box):
    # CADWAIT was applied, then the radio got another value: only CADRSSI, applied since, is still what was tried here
    box.post("/apply", box.form(CADWAIT="500", CADIDLE="300"))
    fields = box.again(CADRSSI="-80")
    box.live["CADWAIT"] = "700"
    box.apply_one("CADRSSI", fields)
    box.post("", box.again())
    assert box.row == {**dict(ROW), "CADIDLE": "300", "CADRSSI": "-80"}


def test_a_power_applied_while_kiss_runs_is_saved_with_kiss(box):
    box.on["r5"] = "kiss"
    box.apply_one("POWER", box.form(POWER="12"))
    box.post("", box.again(), "kiss")
    svc = ControllerService(system=box.daemon.system, paths=Paths(runtime_root=box.root))
    assert next(r["value"] for r in svc.daemon_params_view("kiss", rid="r5")["rows"] if r["name"] == "POWER") == "12"


@pytest.mark.parametrize("stack, name, value, line", [
    ("kiss", "POWER", "12", "KISS puts its own POWER back at a frequency switch or reconnect."),
    ("kiss", "CADWAIT", "1400", ""),
    *(("chat", n, LIVE[n], f"Chat puts its own {n} back at its next message.") for n in daemon_params.RADIO_PARAMS[1:-1]),
    ("chat", "POWER", "12", ""), ("meshcore", "CADWAIT", "1400", ""), ("meshtastic", "CADWAIT", "1400", ""),
    ("meshtastic", "TXMODE", "DIRECT", ""), ("meshcom", "CADWAIT", "1400", ""),
    ("", "SF", "9", "")])
def test_it_says_when_the_running_stack_puts_its_own_value_back(box, stack, name, value, line):
    _on_the_daemon(box, stack)
    text, classes = box.apply_one(name, box.form(**{name: value}))
    assert [n.partition("=")[0] for _rid, n in box.daemon.sets] == [name] and "depnote-ok" in classes
    assert text.endswith(f"(confirmed). {line}".rstrip())


@pytest.mark.parametrize("stack, name, value, keep", [
    ("meshcore", "POWER", "12", ("apply it here", "Save MeshCore", "restart MeshCore")), ("meshcore", "SF", "9", ()),
    ("reticulum", "POWER", "12", ("at most 14 dBm", "apply it here", "Save Reticulum", "restart Reticulum")),
    ("reticulum", "CADWAIT", "1400", ()), ("meshcore", "TXMODE", "DIRECT", ()), ("reticulum", "TXMODE", "DIRECT", ()),
    ("meshcom", "POWER", "12", ("stop MeshCom", "save it in MeshCom's Settings", "start MeshCom")),
    ("meshcom", "TXMODE", "DIRECT", ()), ("meshcom", "TXQUEUE", "0", ()),
    ("meshtastic", "POWER", "12", ("the TX power set in the node", "(0: the highest allowed)", "saved POWER", "region's limit")),
    ("meshtastic", "SF", "9", ())])
def test_it_says_when_a_new_connection_puts_the_stacks_value_back_and_how_to_keep_a_power(box, stack, name, value, keep):
    _on_the_daemon(box, stack)
    text, classes = box.apply_one(name, box.form(**{name: value}))
    line = text.partition("(confirmed).")[2]
    assert box.daemon.sets == [("r5", f"{name}={value}")] and "depnote-ok" in classes
    assert f"puts its own {name} back" in line and "connects to the radio again" in line
    assert ("USB replug" in line) == (stack not in ("meshcore", "meshcom"))  # their connection can outlive one
    at = [line.find(part) for part in keep]
    assert -1 not in at and at == sorted(at)                             # the steps in their order
    assert (daemon_params.KEEP_POWER[stack] in line) == bool(keep)


def test_a_set_the_daemon_refuses_says_why_and_is_not_marked_as_applied(box, monkeypatch):
    _refuses(monkeypatch, "SF")
    box.on["r5"] = "kiss"
    text, classes = box.apply_one("SF", box.form(SF="9"))
    assert "SF=9: FAILED" in text and "refused by the daemon (ERR BUSY)" in text and "depnote-warn" in classes and "puts its own" not in text
    box.live["SF"] = "9"                                          # set by someone else since
    assert "applied_SF" not in box.again()


def test_a_daemon_that_does_not_report_its_values_takes_it_as_sent_with_a_warning(box):
    box.daemon.reports = False                                           # before 1.5.0: Apply live is grey, the rows' Apply is not
    doc = page(box.c, "r5")
    assert all(b.has_attr("disabled") == (b.text == "Apply live") for b in doc.find("button", class_="dpapply"))
    text, classes = box.apply_one("SF", box.form(SF="9"))
    assert "SF=9: SENT (unconfirmed)" in text and "does not report it back" in text and "depnote-warn" in classes


@pytest.mark.parametrize("name, value, why", [("SF", "13", "SF must be in [7, 12]"), ("SF", "", "SF must be an integer"),
                                              ("SYNC", "0x123", "SYNC must be"), ("RESET", "1", "'RESET' is not permitted")])
def test_a_value_or_a_name_the_daemon_does_not_take_sends_nothing(box, name, value, why):
    text, classes = box.apply_one(name, box.form(**{name: value}))
    assert why in text and "depnote-warn" in classes and box.daemon.sets == []


def test_it_is_refused_when_another_stack_runs_than_the_page_showed(box):
    fields = box.form(SF="9")
    box.on["r5"] = "kiss"
    text, _classes = box.apply_one("SF", fields)
    assert "changed after this page was opened" in text and box.daemon.sets == []


def test_it_acts_while_only_the_values_changed(box):
    fields = box.form(SF="9")
    box.live["FREQ"] = "868.100"
    box.apply_one("SF", fields)
    assert box.daemon.sets == [("r5", "SF=9")]


def test_it_holds_the_radios_claim_until_the_daemon_has_answered(box, monkeypatch):
    real, held = ControllerService.daemon_set, []

    def daemon_set(self, *a, **k):
        held.extend(sorted(key for key, n in self._held_counts().items() if n))
        return real(self, *a, **k)
    monkeypatch.setattr(ControllerService, "daemon_set", daemon_set)
    box.apply_one("SF", box.form(SF="9"))
    assert "lifecycle.daemon" in held and any(k.startswith("claim.") for k in held)


# ---- the three settings without a saved value ----

@pytest.mark.parametrize("name, value", [("TXRESULT", "1"), ("GETRSSI", "1"), ("CADPOLL", "100")])
def test_a_setting_without_a_saved_value_has_the_rows_apply_alone(box, name, value):
    box.live.update(CADPOLL="60", TXRESULT="0", GETRSSI="0")
    assert page(box.c, "r5").field_default(f"dp_{name}") == box.live[name]
    fields = box.form(**{name: value})
    assert "Nothing to save" in box.post("", fields)[0] and "Nothing to apply" in box.post("/apply", fields)[0]
    assert box.daemon.sets == []
    text, _classes = box.apply_one(name, fields)
    assert box.daemon.sets == [("r5", f"{name}={value}")] and "applied (confirmed)" in text
    box.post("", box.again())
    assert box.row == dict(ROW)


# ---- the page ----

def test_every_row_has_its_apply_and_a_stacks_own_card_has_none(box):
    buttons = page(box.c, "r5").find("button")
    rows = [b["formaction"] for b in buttons if b.text == "Apply"]
    assert rows == [f"/radio/r5/set/{n}" for n in (*daemon_params.ALL_PARAMS, *daemon_params.LIVE_ONLY)]
    card = parse(box.c.get("/stacks/meshcore/menu/stack-daemon-params-meshcore?radio=r5").get_data(as_text=True))
    assert card.find("button", formaction="/stacks/meshcore/daemon-params/apply") and "/radio/r5/set/" not in str(
        [b["formaction"] for b in card.find("button") if b.has_attr("formaction")])


def test_enter_in_a_field_presses_no_apply(box):
    # a browser's Enter presses the form's first submit button; a disabled one there makes it do nothing
    first = page(box.c, "r5").find("button")[0]
    assert first["type"] == "submit" and first.has_attr("disabled") and first.has_attr("hidden")


def test_the_result_stands_under_the_buttons_of_the_pages_own_address(box):
    b = next(x for x in page(box.c, "r5", LEVEL).find("button") if x.has_attr("formaction") and x["formaction"].endswith("/SF"))
    r = box.c.post(b["formaction"], data={**box.form(SF="9"), "return": LEVEL, "_slot": b["value"], "_csrf": box.token})
    assert r.headers["Location"].startswith(LEVEL)
    doc = parse(box.c.get(r.headers["Location"]).get_data(as_text=True))
    (banner,) = doc.within(doc.find("form", action=PATH)[0]).find("div", class_="panel-result")
    assert "SET SF=9: applied (confirmed)." in doc.within(banner).text


def test_apply_live_names_each_value_on_its_own_line_under_a_warning(box, monkeypatch):
    _refuses(monkeypatch, "CADWAIT")
    slot = next(b["value"] for b in page(box.c, "r5").find("button") if b.text == "Apply live")
    r = box.c.post(f"{PATH}/apply", data={**box.form(CADWAIT="500", CADIDLE="300"), "_slot": slot, "_csrf": box.token})
    doc = parse(box.c.get(r.headers["Location"]).get_data(as_text=True))
    (banner,) = doc.find("div", class_="panel-result")
    lines = [li.text for li in doc.within(banner).find("li")]
    assert banner.has_class("depnote-warn") and "Apply live: PARTIAL: applied 1/2, 1 FAILED" in doc.within(banner).text
    assert len(lines) == 2 and sum("CADWAIT=500" in x and "ERR BUSY" in x for x in lines) == 1
