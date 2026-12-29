"""The daemon's "Daemon radio parameters" page stores what the operator asks for: Save (global) what was changed or applied on
the page, for the radio; Save <stack> the shown values as the running stack's own; Daemon defaults clears the radio's values,
Stack defaults the running stack's, and each fills in the defaults. Through the console's routes, against a daemon that keeps its values."""
import re
import tomllib

import pytest
import radios_fixture
from daemon_page_fixture import FSK, LIVE, PATH, Box, LiveDaemon, page, runs
from htmlq import parse

from lhpc.core import commands, radio_start, radios, reticulum_members
from lhpc.core import config as cfgmod
from lhpc.core.paths import Paths
from lhpc.core.services import ControllerService

NOTHING = "Nothing to save: change or apply a value on this page first."
USED = "Used from the next start; the radio keeps its current values."
BAND = {"r1": "433", "r5": "868"}
LIVE_433 = {**LIVE, "FREQ": "433.900", "SF": "12", "BW": "125", "CR": "5", "PREAMBLE": "8", "LDRO": "AUTO", "POWER": "17"}


class SaveBox(Box):
    def svc(self):
        return ControllerService(system=self.daemon.system, paths=Paths(runtime_root=self.root))

    def put(self, stack, **stored):
        cfgmod.update_stack_config(Paths(runtime_root=self.root), stack, stored, inst=commands.Instance(self.rid))

    def stored(self, stack):
        own = cfgmod.load_stack_config(Paths(runtime_root=self.root), stack, inst=commands.Instance(self.rid))
        return {k: str(v) for k, v in own.items() if str(v)}

    def card(self, stack):
        """{PARAM: value} the stack's own card shows: what its next start uses."""
        return {r["name"]: r["value"] for r in self.svc().daemon_params_view(stack, rid=self.rid)["rows"]}

    def save_stack(self, stack, fields):
        return self.post("", fields, stack)[0]


@pytest.fixture
def box(web, tmp_path, csrf, monkeypatch):
    def make(stack, rid="r5", row=(), **live):
        radios_fixture.write(tmp_path, (radios.Radio(rid, "one", "uputronics", BAND[rid], ce="ce1", dp=row),))
        daemon = LiveDaemon(radios={rid: {**(LIVE if rid == "r5" else LIVE_433), **live}})
        runs(monkeypatch, on := {rid: stack})
        c = web(system=daemon.system)
        return SaveBox(c, csrf(c, "/stacks?dp=daemon"), daemon, on, tmp_path, rid)
    return make


# ---- the buttons ----

@pytest.mark.parametrize("stack, rid, label", [("kiss", "r1", "Save KISS"), ("chat", "r1", "Save Chat"), ("voice", "r1", "Save Voice"),
                                               ("meshcom", "r1", "Save MeshCom"), ("meshcore", "r5", "Save MeshCore"),
                                               ("meshtastic", "r5", "Save Meshtastic"), ("reticulum", "r5", "Save Reticulum")])
def test_the_second_save_button_is_the_running_stacks(box, stack, rid, label):
    b = box(stack, rid)
    if stack == "meshtastic":                                             # on the daemon only with that backend
        radios_fixture.reticulum_backend(b.root, [rid], "daemon", sid=stack)
    button = b.button(label)
    assert button["formaction"] == f"/stacks/{stack}/daemon-params" and not button.has_attr("disabled")
    button = b.button("Stack defaults")
    assert button["formaction"] == f"/stacks/{stack}/daemon-params/reset" and not button.has_attr("disabled")


def test_under_graywolf_the_button_is_kiss(web, tmp_path, csrf, monkeypatch):
    # the real lookup of what uses the daemon, with the launch records of both programs (not the fixture's `runs`)
    radios_fixture.write(tmp_path, (radios.Radio("r1", "low", "loraham", "433"),))
    daemon = LiveDaemon(radios={"r1": dict(LIVE_433)})
    radios_fixture.launch_record(tmp_path, "graywolf", "graywolf", "r1", "433", 4242)
    radios_fixture.launch_record(tmp_path, "kiss", "loraham-kiss-tnc", "r1", "433", 4243)
    radios_fixture.live_records(monkeypatch, [4242, 4243])
    button, = [b for b in page(web(system=daemon.system), "r1").find("button") if b.text == "Save KISS"]
    assert button["formaction"] == "/stacks/kiss/daemon-params"


@pytest.mark.parametrize("name", ["Save stack", "Stack defaults"])
def test_without_a_stack_the_button_is_grey(box, name):
    button = box("").button(name)
    assert button.has_attr("disabled") and button["title"] == "No stack runs on this radio." and not button.has_attr("formaction")


def test_a_stacks_own_card_keeps_its_one_save(box):
    body = box("kiss", "r1").c.get("/stacks/kiss/menu/stack-daemon-params-kiss?radio=r1").get_data(as_text=True)
    doc = parse(body)
    names = [b.text for b in doc.within(doc.find("form", action="/stacks/kiss/daemon-params")[0]).find("button")]
    assert names == ["Save", "Apply live", "Reset to defaults"]


# ---- Save (global) ----

@pytest.mark.parametrize("stack, row, change, after", [
    ("meshcore", (("FREQ", "868.1"),), {"CADWAIT": "1400"}, {"FREQ": "868.1", "CADWAIT": "1400"}),  # the live FREQ is not taken
    ("kiss", (("CADWAIT", "300"),), {"CADWAIT": "500"}, {"CADWAIT": "500"}),                       # the stack's own value too
    ("meshtastic", (), {"CADWAIT": "1500"}, {"CADWAIT": "1500"}),                                    # the daemon's default too
    ("meshcore", (("CADWAIT", "900"),), {"CADWAIT": ""}, {}),                                        # emptied: cleared
])
def test_save_global_stores_the_changed_value_alone(box, stack, row, change, after):
    b = box(stack, row=row, CADWAIT="1000")
    if stack == "kiss":
        b.put("kiss", dp_CADWAIT="500")
        b.live["CADWAIT"] = "600"
    text, classes = b.post("", b.form(**change))
    (name, value), = change.items()
    assert b.row == after and b.daemon.sets == [] and "depnote-ok" in classes
    assert text == f"saved the daemon settings of r5: {name} {value or 'cleared'}. {USED}"


def test_meshtastic_starts_with_the_default_saved_for_the_radio(box):
    # Meshtastic's own CADWAIT is 1000; the radio's saved 1500 is also the daemon's default, and must be kept as a saved value
    b = box("meshtastic", CADWAIT="1000")
    radios_fixture.reticulum_backend(b.root, ["r5"], "daemon", sid="meshtastic")
    assert b.card("meshtastic")["CADWAIT"] == "1000"
    b.post("", b.form(CADWAIT="1500"))
    assert b.card("meshtastic")["CADWAIT"] == "1500"


def test_two_saves_after_each_other_keep_both_values(box):
    b = box("meshcore")
    b.post("", b.form(CADWAIT="1400"))
    b.post("", b.again(CADRSSI="-80"))
    assert b.row == {"CADWAIT": "1400", "CADRSSI": "-80"}


@pytest.mark.parametrize("action, row, sets", [("", {"MODE": "FSK"}, []), ("/apply", {}, [("r5", "MODE=FSK POWER=14 FREQ=869.618")])])
def test_save_global_and_apply_live_take_fsk(box, action, row, sets):
    b = box("meshcore")
    b.post(action, b.form(MODE="FSK"))
    assert b.row == row and b.daemon.sets == sets


def test_save_without_a_change_stores_nothing(box):
    b = box("meshcore", row=(("SF", "9"),))
    text, classes = b.post("", b.form())
    assert text == NOTHING and "depnote-warn" in classes and b.row == {"SF": "9"}


# ---- what was applied on the page ----

def test_an_applied_value_is_saved_and_only_once(box):
    b = box("meshcore", row=(("FREQ", "868.1"),))
    b.post("/apply", b.form(CADWAIT="500"))
    b.post("", b.again())
    assert b.row == {"FREQ": "868.1", "CADWAIT": "500"}
    assert b.post("", b.again())[0] == NOTHING                        # the Save ended it


@pytest.mark.parametrize("fsk", [False, True])
def test_a_sync_word_the_daemon_spells_another_way_is_the_applied_one(box, fsk):
    b = box("meshcore", row=(("SYNC", "0x2b"),) if fsk else ())
    if not fsk:
        b.post("/apply", b.form(SYNC="0x2b"), meanwhile=lambda: b.live.update(SYNC="0x2B"))
        b.post("", b.again())
        assert b.row["SYNC"].lower() == "0x2b"
    else:
        b.live.update(MODE="FSK", SF="-")
    text = b.post("/apply", b.form(CADWAIT="1400"))[0]
    assert "applied 1/1" in text and b.daemon.sets[-1] == ("r5", "CADWAIT=1400")


def test_a_new_visit_forgets_what_was_applied(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    assert b.post("", b.form())[0] == NOTHING and b.row == {}


@pytest.mark.parametrize("action, filled", [("/apply", ("500", "500")), ("/reset", ("1500", None))])
def test_what_an_action_leaves_is_shown_once(box, action, filled):
    # its address opened again (a reload, the browser's Back, a bookmark) is the page as on any visit
    b = box("meshcore", CADWAIT="900")
    r = b.c.post(PATH + action, data={**b.form(CADWAIT="500"), "_csrf": b.token,
                                      "_level": "daemon/stack-daemon-params-daemon"})       # from the Apps page: stacks_state.js
    b.c.get("/stacks/kiss/menu/stack-daemon-params-kiss")             # another stack's card takes nothing
    b.url = r.headers["Location"]
    landing, sent = b.reload(), len(b.daemon.sets)
    assert (landing["dp_CADWAIT"], landing.get("applied_CADWAIT")) == filled
    again = b.reload(CADRSSI="-80")
    assert again["dp_CADWAIT"] == b.live["CADWAIT"] and "applied_CADWAIT" not in again
    b.post("/apply", again)
    assert b.daemon.sets[sent:] == [("r5", "CADRSSI=-80")]
    b.post("", b.reload(CADIDLE="300"))
    assert b.row == {"CADIDLE": "300"}


def test_applied_then_edited_stores_the_edited_value(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    b.post("", b.again(CADWAIT="700"))
    assert b.row == {"CADWAIT": "700"}


def test_an_applied_value_is_not_sent_again(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    assert b.post("/apply", b.again())[0] == "Apply live: Nothing to apply: change a value first."
    assert b.daemon.sets == [("r5", "CADWAIT=500")]


def test_a_second_apply_keeps_the_first_ones_value(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    b.post("/apply", b.again(CADRSSI="-80"))
    b.post("", b.again())
    assert b.row == {"CADWAIT": "500", "CADRSSI": "-80"}


@pytest.mark.parametrize("then_apply, after", [(False, {}), (True, {"CADRSSI": "-80"})])
def test_an_applied_value_the_radio_no_longer_has_is_not_saved(box, then_apply, after):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"), meanwhile=lambda: b.live.update(CADWAIT="700"))
    fields = b.again()
    if then_apply:
        b.post("/apply", {**fields, "dp_CADRSSI": "-80"},             # and has it again: still not this page's
               meanwhile=lambda: b.live.update(CADWAIT="500"))
        fields = b.again()
    b.post("", fields)
    assert b.row == after


def test_a_value_applied_under_another_stack_is_not_saved(box):
    b = box("kiss")
    b.post("/apply", b.form(CADWAIT="500"), meanwhile=lambda: b.on.update(r5="meshcore"))
    b.post("", b.again(CADRSSI="-80"))
    assert b.row == {"CADRSSI": "-80"}


def test_a_value_applied_on_another_radio_is_not_saved(box):
    b = box("meshcore", CADWAIT="500")
    for where, row in (("r1", {}), ("r5", {"CADWAIT": "500"})):
        with b.c.session_transaction() as session:
            session["_dp_left"] = f"meshcore@{where},CADWAIT:500"
        b.post("", b.form())
        assert b.row == row


def test_a_refused_set_is_not_marked_as_applied(box, monkeypatch):
    b = box("meshcore", CADRSSI="-80")
    real = LiveDaemon.request
    monkeypatch.setattr(LiveDaemon, "request", lambda self, path, payload, *a: (
        b"ERR BUSY\n" if payload.startswith(b"SET CADWAIT") else real(self, path, payload, *a)))
    fields = b.form(CADWAIT="500", CADIDLE="300")
    b.live["CADWAIT"] = "1500"
    assert "PARTIAL" in b.post("/apply", fields, meanwhile=lambda: b.live.update(CADWAIT="500"))[0]      # by someone else
    b.post("", b.again())
    assert b.row == {"CADIDLE": "300"}


def test_a_refusal_keeps_the_mark_and_a_page_out_of_date_drops_it(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    b.post("/apply", b.again(FREQ="12"))                             # refused: not a frequency of this radio
    assert b.again()["applied_CADWAIT"] == "500"
    b.post("", b.again(FREQ="12"))
    assert b.again()["applied_CADWAIT"] == "500"
    fields = b.again()
    b.live["CADRSSI"] = "-70"
    assert "changed after this page was opened" in b.post("", fields)[0]
    assert "applied_CADWAIT" not in b.again()


# ---- Save <stack> ----

def test_save_meshcore_keeps_what_was_tried_live(box):
    b = box("meshcore")
    b.post("/apply", b.form(SF="9"))
    text = b.save_stack("meshcore", b.again())
    assert text.startswith("saved the daemon settings of meshcore@r5; ") and USED in text
    assert "MODE, TXMODE: not saved, MeshCore sets them" in text and "POWER: not changed here, 14 dBm stays saved." in text
    svc = b.svc()
    svc.write_config_files("meshcore", inst=commands.Instance("r5"))
    (path,) = [p for p in (b.root / "config" / "files").rglob("meshcore.toml")]
    assert str(tomllib.loads(path.read_text())["radio"]["spreading_factor"]) == "9" and b.row == {}


@pytest.mark.parametrize("change, power, named", [({"CADWAIT": "1400"}, "10", True), ({"POWER": "12"}, "12", False)])
def test_save_kiss_takes_power_only_when_it_was_changed(box, change, power, named):
    b = box("kiss", "r1", FREQ="433.775")
    b.put("kiss", dp_POWER="10")                                     # waits for KISS's next start; the radio still has 17
    text = b.save_stack("kiss", b.form(**change))
    assert b.card("kiss")["POWER"] == power and ("POWER: not changed here, 10 dBm stays saved." in text) is named
    assert b.card("kiss")["CADWAIT"] == change.get("CADWAIT", "1500")


def test_an_applied_power_is_saved_with_the_stack(box):
    b = box("meshcore")
    b.post("/apply", b.form(POWER="12"))
    text = b.save_stack("meshcore", b.again())
    assert b.card("meshcore")["POWER"] == "12" and "POWER" not in text


def test_a_power_apply_live_skipped_is_not_saved_as_applied(box):
    b = box("kiss", "r1", FREQ="433.775")                             # the radio has 17
    b.put("kiss", dp_POWER="5")
    b.post("/apply", b.form(POWER="10", CADWAIT="1400"))
    fields = b.again()
    assert "applied_CADWAIT" in fields and "applied_POWER" not in fields
    b.save_stack("kiss", fields)
    assert b.card("kiss")["POWER"] == "5" and b.card("kiss")["CADWAIT"] == "1400"


def test_a_value_the_radio_does_not_report_stays_the_stacks(box):
    b = box("meshcore", row=(("SF", "12"),), MODE="FSK", SF="-")
    b.put("meshcore", dp_SF="8")
    text = b.save_stack("meshcore", b.form(CADWAIT="1400"))
    assert b.card("meshcore")["SF"] == "8" and b.card("meshcore")["CADWAIT"] == "1400"
    assert "SF: not changed here, 8 stays saved." in text


SPLITS = [("kiss", {"tx_freq": "433.900"}, "433.775", "433.900"),                              # RX its default
          ("kiss", {"rx_freq": "433.800", "tx_freq": "433.900"}, "433.800", "433.900"),
          ("kiss", {"rx_freq": "433.800"}, "433.800", "433.775"),                                # TX its default
          ("chat", {"file_tx_freq": "433.900"}, "433.775", "433.900"),
          ("chat", {"file_rx_freq": "433.800", "file_tx_freq": "433.900"}, "433.800", "433.900"),
          ("chat", {"file_rx_freq": "433.800"}, "433.800", "433.775")]


@pytest.mark.parametrize("freq", ["left", "the RX value", "433.850", "applied"])
@pytest.mark.parametrize("stack, stored, rx, tx", SPLITS)
def test_save_stack_never_touches_two_different_frequencies(box, stack, stored, rx, tx, freq):
    b = box(stack, "r1")                                                         # the radio reports 433.900
    b.put(stack, **stored)
    fields = b.form(CADWAIT="1400")
    if freq == "applied":
        fields = {**fields, "dp_FREQ": "433.900", "applied_FREQ": "433.900"}
    elif freq != "left":
        fields["dp_FREQ"] = rx if freq == "the RX value" else freq
    text = b.save_stack(stack, fields)
    label = {"kiss": "KISS", "chat": "Chat"}[stack]
    assert f"FREQ: not saved, {label} has RX {rx} and TX {tx}. Change them in {label}'s Settings." in text
    assert {k: v for k, v in b.stored(stack).items() if "freq" in k} == stored       # absent keys stay absent
    assert b.card(stack)["CADWAIT"] == "1400"


@pytest.mark.parametrize("stored", [{}, {"rx": "433.8", "tx": "433.800"}], ids=["defaults", "equal, other decimals"])
@pytest.mark.parametrize("stack, rx, tx", [("kiss", "rx_freq", "tx_freq"), ("chat", "file_rx_freq", "file_tx_freq")])
def test_save_stack_stores_one_frequency_for_both(box, stack, rx, tx, stored):
    b = box(stack, "r1")
    if stored:
        b.put(stack, **{rx: stored["rx"], tx: stored["tx"]})
    text = b.save_stack(stack, b.form(FREQ="433.850"))
    assert "FREQ: not saved" not in text
    assert {k: v for k, v in b.stored(stack).items() if "freq" in k} == {rx: "433.850", tx: "433.850"}


def test_save_meshcom_names_the_nodes_values_and_stores_power(box):
    b = box("meshcom", "r1", POWER="14")
    text = b.save_stack("meshcom", b.form(SF="9", POWER="12"))
    assert "MODE, FREQ, SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC, TXMODE, TXQUEUE: not saved, MeshCom's node sets them" in text
    assert b.card("meshcom")["POWER"] == "12" and b.card("meshcom")["SF"] == "11"


def test_a_nodes_value_the_radio_does_not_report_is_named_as_the_nodes(box):
    text = (b := box("meshcom", "r1", MODE="FSK", SF="-")).save_stack("meshcom", b.form(CADWAIT="1400"))
    assert "FREQ, SF, BW" in text and "SF: not changed here" not in text


def test_save_kiss_names_a_mode_of_fsk_as_its_own(box):
    b = box("kiss", "r1", FREQ="433.775")
    text = b.save_stack("kiss", b.form(MODE="FSK", CADWAIT="1400"))
    assert "MODE: not saved, KISS sets it" in text and b.card("kiss")["CADWAIT"] == "1400" and b.card("kiss")["MODE"] == "LORA"


def test_save_reticulum_refuses_fsk(box):
    b = box("reticulum", FREQ="868.500")
    radios_fixture.reticulum_backend(b.root, ["r5"], "daemon")
    assert "MODE stays LORA" in b.save_stack("reticulum", b.form(MODE="FSK", CADWAIT="1400"))
    assert b.card("reticulum")["CADWAIT"] == "1500"


@pytest.mark.parametrize("live, framing", [("18", "yes"), ("24", "no")], ids=["framing-on", "switched-off-not-restarted"])
def test_save_reticulum_stores_no_preamble(box, live, framing):
    b = box("reticulum", FREQ="868.500", BW="125.0", PREAMBLE=live)
    radios_fixture.reticulum_backend(b.root, ["r5"], "daemon")
    b.put("reticulum", file_rnode_framing=framing)
    text = b.save_stack("reticulum", b.form(CADWAIT="1400"))
    # red-before: the radio's present PREAMBLE is stored as if it had been typed, and beats the calculation from then on
    assert "dp_PREAMBLE" not in b.stored("reticulum") and b.stored("reticulum")["dp_CADWAIT"] == "1400"
    assert re.search(r"PREAMBLE\b.*not saved.*Reticulum", text)


def test_save_reticulum_on_the_daemons_page_reloads_nothing(box, monkeypatch):
    b = box("reticulum", FREQ="868.500")
    radios_fixture.reticulum_backend(b.root, ["r5"], "daemon")
    asked = []
    monkeypatch.setattr(reticulum_members, "after_save", lambda svc, target, inst: asked.append(inst.rid) or [])
    text = b.save_stack("reticulum", b.form(CADWAIT="1400"))
    assert asked == [] and b.card("reticulum")["CADWAIT"] == "1400" and "Used from the next start or connect;" in text
    b.c.post("/stacks/reticulum/daemon-params", data={"_csrf": b.token, "radio": "r5", "dp_CADWAIT": "1300"})    # its own page
    assert asked == ["r5"]


@pytest.mark.parametrize("now", ["", "meshcore"])
def test_save_stack_after_the_stack_changed_stores_nothing(box, now):
    b = box("kiss")
    fields = b.form(CADWAIT="1400")
    b.on["r5"] = now
    assert "changed after this page was opened" in b.save_stack("kiss", fields) and b.stored("kiss") == {}


def test_save_stack_is_the_running_stacks_alone(box):
    # the page showed KISS, the form is posted to Voice's save
    b = box("kiss", "r1")
    assert "changed after this page was opened" in b.save_stack("voice", b.form(CADWAIT="1400"))
    assert b.stored("voice") == b.stored("kiss") == {}


# ---- Reset ----

# the daemon's defaults for r5 that differ from what the radio uses (LIVE, with a CADWAIT of 900)
DEFAULTS = {"FREQ": "869.525", "SF": "12", "BW": "125.0", "CR": "5", "PREAMBLE": "8", "LDRO": "AUTO", "POWER": "17", "CADWAIT": "1500"}


def test_reset_fills_in_the_defaults_and_save_kiss_takes_them(box):
    b = box("kiss", "r1", row=(("SF", "9"), ("POWER", "10")), FREQ="433.500", SF="10", POWER="17")
    b.put("kiss", dp_POWER="5", dp_SF="7")
    before = b.stored("kiss")
    text, _classes = b.post("/reset", b.form())
    assert b.row == {} and b.stored("kiss") == before and b.daemon.sets == []
    assert text == "Cleared the values saved for r1. The fields show the daemon's defaults; nothing was sent to the radio."
    fields = b.again()
    assert (fields["dp_SF"], fields["shown_SF"]) == ("12", "10") and fields["dp_POWER"] == fields["shown_POWER"] == "17"
    text = b.save_stack("kiss", fields)
    assert b.card("kiss")["SF"] == "12" and b.card("kiss")["POWER"] == "5" and "POWER: not changed here, 5 dBm stays saved." in text


def test_reset_then_save_kiss_takes_a_default_power_that_differs_from_the_live_one(box):
    b = box("kiss", "r1", FREQ="433.775", POWER="11")
    b.put("kiss", dp_POWER="5")
    b.post("/reset", b.form())
    b.save_stack("kiss", b.again())
    assert b.card("kiss")["POWER"] == "17"


def test_reset_then_apply_live_sends_the_defaults(box):
    b = box("meshcore", CADWAIT="900")
    b.post("/reset", b.form())
    b.post("/apply", b.again())
    assert dict(s.split("=") for _rid, s in b.daemon.sets) == DEFAULTS and len(b.daemon.sets) == len(DEFAULTS)


def test_reset_then_save_global_stores_the_defaults_the_radio_does_not_use(box):
    b = box("meshcore", row=(("SF", "9"),), CADWAIT="900")
    b.post("/reset", b.form())
    b.post("", b.again())
    assert b.row == DEFAULTS and b.daemon.sets == []


def test_after_a_reset_the_page_does_not_call_the_defaults_the_values_in_use(box):
    b = box("meshcore")
    live, defaults = "The values this radio uses now.", "The daemon's defaults; nothing was sent to the radio."

    def said(text):
        return [line for line in (live, defaults) if line in " ".join(text.replace("&#39;", "'").split())]

    assert said(b.c.get("/stacks?dp=daemon&radio=r5").get_data(as_text=True)) == [live]
    b.post("/reset", b.form())
    assert said(b.text) == [defaults]
    b.post("/apply", b.again())
    assert said(b.text) == [live]                                     # sent: what the radio uses


def test_a_refused_reset_keeps_the_live_values_in_the_fields(box):
    b = box("meshcore", row=(("SF", "9"),))
    fields = b.form()
    b.on["r5"] = "kiss"
    text, _classes = b.post("/reset", fields, meanwhile=lambda: b.on.update(r5="meshcore"))      # the stack of the form again
    assert "changed after this page was opened" in text and b.row == {"SF": "9"}
    assert b.again()["dp_SF"] == b.again()["shown_SF"] == "8"


def test_reset_forgets_what_was_applied(box):
    b = box("meshcore")
    b.post("/apply", b.form(CADWAIT="500"))
    assert b.again()["applied_CADWAIT"] == "500"
    b.post("/reset", b.again())
    assert "dp_CADWAIT" in b.again() and "applied_CADWAIT" not in b.again()


# ---- Stack defaults ----

# per stack: its radio, what is stored as its own (its CADWAIT among it), the rows the result says it does not fill in
STACKS = [("kiss", "r1", {"dp_CADWAIT": "700", "dp_SF": "7", "rx_freq": "433.800", "tx_freq": "433.900"}, "MODE: not changed here, KISS sets it."),
          ("chat", "r1", {"dp_CADWAIT": "700", "file_rx_freq": "433.800"},
           "SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC: not changed here, Chat sets them."),
          ("voice", "r1", {"dp_CADWAIT": "700", "file_sf": "9"}, ""),
          ("meshcom", "r1", {"dp_CADWAIT": "700"},
           "MODE, FREQ, SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC, TXMODE, TXQUEUE: not changed here, MeshCom's node sets them."),
          ("meshcore", "r5", {"dp_CADWAIT": "700", "dp_SF": "9"}, "MODE, TXMODE: not changed here, MeshCore sets them."),
          ("meshtastic", "r5", {"dp_CADWAIT": "700"},
           "MODE, FREQ, SF, BW, CR, CRC, LDRO, PREAMBLE, SYNC: not changed here, Meshtastic's node sets them."),
          ("reticulum", "r5", {"dp_CADWAIT": "700", "dp_SF": "9"}, "PREAMBLE: not changed here, Reticulum sets it.")]


@pytest.mark.parametrize("stack, rid, own, left", STACKS, ids=[s[0] for s in STACKS])
def test_stack_defaults_gives_the_running_stack_its_defaults_back(box, stack, rid, own, left):
    other, row = "voice" if stack == "kiss" else "kiss", {"CADIDLE": "300"}
    b = box(stack, rid, row=tuple(row.items()), CADWAIT="600", CADIDLE="400", PREAMBLE="12")
    if stack in ("meshtastic", "reticulum"):
        radios_fixture.reticulum_backend(b.root, [rid], "daemon", sid=stack)
    defaults = b.card(stack)
    b.put(stack, **own)
    b.put(other, dp_CADWAIT="800")
    if stack == "kiss":
        assert radio_start.split_freq(b.svc(), stack, rid)
    theirs, live = b.stored(other), dict(b.live)
    text, classes = b.post("/reset", b.form(), stack)
    card = b.card(stack)
    # a value saved for the radio does not stand in for the stack's listen-before-talk default
    idle = {"meshcom": "28", "reticulum": "50"}.get(stack, "250")
    assert card == {**defaults, "CADIDLE": idle}
    if stack == "kiss":
        assert not radio_start.split_freq(b.svc(), stack, rid)
    assert b.daemon.sets == [] and b.live == live and b.row == row and b.stored(other) == theirs
    label = b.svc().daemon_params_view("daemon", rid=rid)["running_label"]
    assert "depnote-ok" in classes and label in text and rid in text and "nothing was sent" in text and "POWER:" not in text
    if left:
        assert left.partition(":")[0] + ":" in text and "sets" in text
    assert text.count("not changed here") == bool(left)
    names, fields = left.partition(":")[0].split(", "), b.again()
    assert {n: fields[f"dp_{n}"] for n in card} == {n: fields[f"shown_{n}"] if n in names else v for n, v in card.items()}
    assert fields["dp_CADWAIT"] != fields["shown_CADWAIT"] == "600"
    assert f"What {label} starts with" in " ".join(b.text.split())


def test_stack_defaults_names_a_power_saved_for_the_radio(box):
    b = box("kiss", "r1", row=(("POWER", "10"),), FREQ="433.775")
    b.put("kiss", dp_POWER="5")
    text = b.post("/reset", b.form(), "kiss")[0]
    assert "POWER: 10 dBm" in text and "r1" in text and b.again()["dp_POWER"] == "10" and b.row == {"POWER": "10"}


def test_stack_defaults_then_apply_live_sends_them(box):
    b = box("meshcore", CADWAIT="900", SF="12")
    b.put("meshcore", dp_SF="12")
    b.post("/reset", b.form(), "meshcore")
    b.post("/apply", b.again())
    assert sorted(b.daemon.sets) == [("r5", "CADWAIT=1500"), ("r5", "SF=8")]


def test_stack_defaults_reloads_no_joined_reticulum_radio(box, monkeypatch):
    b = box("reticulum", FREQ="868.500")
    radios_fixture.reticulum_backend(b.root, ["r5"], "daemon")
    b.put("reticulum", dp_SF="9")
    asked = []
    monkeypatch.setattr(reticulum_members, "after_save", lambda svc, target, inst: asked.append(inst.rid) or [])
    b.post("/reset", b.form(), "reticulum")
    assert asked == [] and b.card("reticulum")["SF"] == "8"


def test_stack_defaults_works_while_the_radio_reports_no_values(box):
    b = box("kiss", "r1")
    b.daemon.reports = False
    b.put("kiss", dp_SF="7")
    b.post("/reset", b.form(), "kiss")
    assert b.card("kiss")["SF"] == "12" and b.again()["dp_SF"] == "12" and b.button("Apply live").has_attr("disabled")


@pytest.mark.parametrize("now, posted", [("", "kiss"), ("voice", "kiss"), ("voice", "voice"), ("kiss", "voice")])
def test_stack_defaults_is_the_stack_the_page_showed_alone(box, now, posted):
    b = box("kiss", "r1")
    b.put("kiss", dp_SF="7")
    b.put("voice", dp_CADWAIT="700")
    before, fields = (b.stored("kiss"), b.stored("voice")), b.form()
    b.on["r1"] = now
    assert "changed after this page was opened" in b.post("/reset", fields, posted)[0]
    assert (b.stored("kiss"), b.stored("voice")) == before


# ---- back to the page's own address ----

@pytest.mark.parametrize("button, filled", [("Apply live", ("1400", "1400")), ("Save (global)", ("900", None)),
                                            ("Save MeshCore", ("900", None)), ("Daemon defaults", ("1500", None)),
                                            ("Stack defaults", ("1500", None))])
def test_every_button_returns_to_the_pages_own_address(box, button, filled):
    b = box("meshcore", CADWAIT="900")
    url = "/stacks/daemon/menu/stack-daemon-params-daemon?radio=r5"
    doc = parse(b.c.get(url).get_data(as_text=True))
    b1 = next(x for x in doc.within(doc.find("form", action=PATH)[0]).find("button") if x.text == button)
    fields = {**b.form(CADWAIT="1400"), "return": url, "_slot": b1["value"], "_csrf": b.token}
    r = b.c.post(b1["formaction"] if b1.has_attr("formaction") else PATH, data=fields)
    assert r.headers["Location"] == url + "#stack-daemon-params-daemon"
    b.url = r.headers["Location"]
    fields = b.reload()                                               # and the page there carries on what the button did
    assert (fields["dp_CADWAIT"], fields.get("applied_CADWAIT")) == filled


# ---- Apply live of MODE: the values typed with it go in its SET, in the place of the ones in effect ----

@pytest.mark.parametrize("typed, sets", [
    ({"MODE": "FSK", "POWER": "3"}, ["MODE=FSK POWER=3 FREQ=869.618"]),
    ({"MODE": "FSK", "PREAMBLE": "64", "SYNC": "0x37"}, ["MODE=FSK POWER=5 FREQ=869.618 PREAMBLE=64 SYNC=0X37"]),
    ({"MODE": "FSK", "FREQ": "869.8", "CADWAIT": "1400"}, ["MODE=FSK POWER=5 FREQ=869.8", "CADWAIT=1400"])])
def test_apply_live_of_mode_sends_the_typed_values_with_it(box, typed, sets):
    b = box("meshcore", POWER="5")
    text, classes = b.post("/apply", b.form(**typed))
    assert [line for _rid, line in b.daemon.sets] == sets and b.row == {}
    assert f"applied {len(typed)}/{len(typed)}" in text and f"({len(typed)} confirmed" in text and "depnote-ok" in classes


def test_apply_live_back_to_lora_sends_the_typed_lora_values_with_it(box):
    b = box("meshcore", **{**FSK, "POWER": "5"})
    text, _classes = b.post("/apply", b.form(MODE="LORA", SF="9"))
    assert b.daemon.sets == [("r5", "MODE=LORA POWER=5 FREQ=869.525 SF=9")] and b.live["SF"] == "9" and "applied 2/2" in text


def test_apply_live_of_mode_with_a_refused_power_leaves_the_radio_as_it_was(box):
    b = box("meshcore", POWER="5")
    b.daemon.refuses = "POWER"
    text, classes = b.post("/apply", b.form(MODE="FSK", POWER="3"))
    assert "FAILED to apply any of 2" in text and "MODE=FSK POWER=3: " in text and "ERR BUSY" in text and "depnote-warn" in classes
    assert b.daemon.sets == [] and (b.live["MODE"], b.live["POWER"]) == ("LORA", "5")


def test_apply_live_after_a_refused_mode_sends_no_other_radio_value(box):
    b = box("meshcore", POWER="5")
    b.daemon.refuses = "MODE"
    text, classes = b.post("/apply", b.form(MODE="FSK", POWER="3", SF="9", CADWAIT="1400"))
    assert [line for _rid, line in b.daemon.sets] == ["CADWAIT=1400"] and (b.live["SF"], b.live["POWER"]) == ("8", "5")
    assert "PARTIAL: applied 1/4, 3 FAILED" in text and "SF=9: not sent" in text and "depnote-warn" in classes


def test_apply_live_after_a_mode_that_is_not_confirmed_sends_the_others(box):
    b = box("meshcore", POWER="5")
    form = b.form(MODE="FSK", SF="9", CADWAIT="1400")
    b.daemon.silent = {"GET RADIO": 3}                                   # the page's, MODE's, and this one: after its SET
    text, _classes = b.post("/apply", form)
    assert [line for _rid, line in b.daemon.sets] == ["MODE=FSK POWER=5 FREQ=869.618", "SF=9", "CADWAIT=1400"]
    assert "read-back is unavailable" in text and "SF=9: not sent" not in text


def test_apply_live_says_that_fsk_does_not_take_a_lora_value(box):
    b = box("meshcore", POWER="5")
    text, _classes = b.post("/apply", b.form(MODE="FSK", POWER="3", SF="9"))
    assert "PARTIAL: applied 2/3, 1 FAILED" in text and "daemon reports SF=-" in text
