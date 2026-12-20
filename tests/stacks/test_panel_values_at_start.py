"""A stack starts with its card's radio values: what is saved on the daemon panel of KISS, Chat, Voice, MeshCore or MeshCom
is what its config file holds at the start, a value LHPC finds stored is never replaced or rounded, and a Save changes only
what differs from what the card shows. Through the public save, view, reset and write calls and the files on disk."""
import tomllib

import pytest
import radios_fixture

from lhpc.core import commands, daemon_params, radio_start, radios
from lhpc.core import config as cfgmod
from lhpc.core.manifest import load_manifest
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from lhpc.data.meshcore_host.meshcore_host.config import RF_PRESETS

R1 = commands.Instance("r1")
BAND = {"meshcore": "868"}
SPLIT = [("kiss", "rx_freq", "tx_freq"), ("chat", "file_rx_freq", "file_tx_freq")]


class Box:
    """A runtime with the radio r1 on the band of stack `sid`, and the stack's stored settings, card and config file."""

    def __init__(self, tmp_path, sid, model="loraham", **fake):
        band = BAND.get(sid, "433")
        radios_fixture.write(tmp_path, (radios.Radio("r1", "low", model, band),))
        self.tmp, self.sid, self.fake = tmp_path, sid, FakeSystem(**fake)
        self.svc = ControllerService(system=self.fake.system, paths=Paths(runtime_root=tmp_path))

    def put(self, **stored):
        cfgmod.update_stack_config(self.svc._paths, self.sid, stored, inst=R1)
        self.svc._invalidate_config()

    def stored(self):
        return {k: str(v) for k, v in cfgmod.load_stack_config(self.svc._paths, self.sid, inst=R1).items() if str(v)}

    def rows(self):
        return {r["name"]: r for r in self.svc.daemon_params_view(self.sid, rid="r1")["rows"]}

    def card(self):
        return {n: r["value"] for n, r in self.rows().items()}

    def save(self, **changed):
        return self.svc.save_daemon_params(self.sid, changed, rid="r1")

    def save_card(self, **changed):
        """Save of the whole card as it shows now, with `changed` typed over it."""
        return self.save(**{**self.card(), **changed})

    def radio(self, **values):
        assert self.svc.save_daemon_params("daemon", values, rid="r1").ok

    def argv(self, component):
        """The command line a start of `component` runs with the stored settings."""
        inst = commands.Instance("r1", band=BAND.get(self.sid, "433"))
        comp = next(c for s in load_manifest() for c in s.components if c.id == component)
        return commands.expand_argv(comp.run_argv, comp, self.svc.stack_config(comp.id, inst.band, inst), self.svc.config().operator, str(self.tmp), "/src",
                                    inst.band, inst=inst)

    def file(self, target=""):
        """{key: value} of the config file LHPC writes for a start of the stack, or of its component `target`."""
        written = self.svc.write_config_files(target or self.sid, inst=R1)
        assert [w.status for w in written] == ["written"], written
        text = next(p for p in (self.tmp / "config/files").rglob("*") if p.is_file()).read_text()
        if self.sid == "meshcore":
            return {k: str(v) for k, v in tomllib.loads(text)["radio"].items()}
        return dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln)


@pytest.fixture
def box(tmp_path):
    return lambda sid, **kw: Box(tmp_path, sid, **kw)


# ---- what the card says reaches the stack's file ----

@pytest.mark.parametrize("sid, want", [
    ("kiss", {"sf": "9", "bw": "250.0", "ldro": "AUTO", "rx_freq": "433.900", "tx_freq": "433.900", "power": "11", "preamble": "65535"}),
    ("voice", {"433_sf": "9", "433_bw": "250.0", "433_ldro": "2", "433_freq": "433.900", "433_power": "11",
               "433_preamble": "65535"}),
    ("meshcore", {"spreading_factor": "9", "bandwidth": "250000", "ldro": "AUTO", "frequency": "869525000", "txpower": "11",
                  "preamble": "65535"})])
def test_the_file_holds_what_was_saved_on_the_card(box, sid, want):
    b = box(sid)
    freq = "869.525" if sid == "meshcore" else "433.900"
    b.put(**({"file_ldro": "0"} if sid == "voice" else {"dp_LDRO": "1"}))
    assert b.save(SF="9", BW="250.0", LDRO="AUTO", FREQ=freq, POWER="11", PREAMBLE="65535").ok
    got = b.file()
    if sid == "kiss":                              # its two frequencies are start options
        argv = b.argv("loraham-kiss-tnc")
        got |= {k: argv[argv.index(f"--{k[:2]}-freq") + 1] for k in ("rx_freq", "tx_freq")}
    assert {k: got.get(k) for k in want} == want


@pytest.mark.parametrize("sid", ["kiss", "chat", "voice", "meshcore", "meshcom"])
def test_a_start_takes_every_limit_its_card_shows(box, sid):
    # no other stack's limit (Reticulum's preamble and lowest POWER); a limit of the stack's own settings row is refused by the save
    b = box(sid, model="waveshare-sx1262")                                  # POWER from 0
    for name, row in b.rows().items():
        for value in (row["num"] or {}).values() if not row["app_owned"] else ():
            saved = b.save(**{name: value})
            assert saved.ok or (sid, name) == ("meshcore", "FREQ") and "frequency: " in saved.summary, saved
            written = [w.status for w in b.svc.write_config_files(sid, inst=R1)]
            assert written == ([] if sid == "meshcom" else ["written"]), (name, value)         # MeshCom's go to the daemon alone


def test_voice_takes_a_lower_case_auto(box):
    b = box("voice")
    b.put(file_ldro="0")
    assert b.save(LDRO="auto").ok
    assert b.card()["LDRO"] == "AUTO" and b.file()["433_ldro"] == "2"


def test_a_start_of_the_component_alone_writes_the_same_file(box):
    b = box("meshcore")
    assert b.save(SF="9", FREQ="869.525").ok
    assert b.file("meshcore-node") == b.file() and b.file()["spreading_factor"] == "9"


def test_chats_frequency_is_the_one_of_its_config_file(box):
    b = box("chat")
    assert b.save(FREQ="433.900").ok
    assert {k: b.stored()[k] for k in ("file_rx_freq", "file_tx_freq")} == {"file_rx_freq": "433.900", "file_tx_freq": "433.900"}
    assert "433.900" in b.file().values()


@pytest.mark.parametrize("sid, band, keys", [("voice", "433", {"FREQ": "433_freq", "SF": "433_sf", "POWER": "433_power"}),
                                             ("meshcore", "868", {"FREQ": "frequency", "SF": "spreading_factor", "POWER": "txpower"})])
def test_the_radios_own_saved_values_stay_out_of_the_file(box, sid, band, keys):
    b = box(sid)
    before = b.file()
    b.radio(FREQ="434.100" if band == "433" else "869.100", SF="12", POWER="5")
    after = b.file()
    assert {k: after.get(k) for k in keys.values()} == {k: before.get(k) for k in keys.values()}


def test_a_meshcore_preset_gives_the_cards_starting_values_and_a_saved_value_wins(box):
    b = box("meshcore")
    b.put(file_preset="eu_uk_long")
    assert (b.card()["SF"], b.card()["FREQ"]) == ("11", "869.525")
    assert not {"spreading_factor", "bandwidth", "frequency"} & set(b.file())        # the host takes them from the preset
    assert b.save_card(SF="8").ok
    b.put(file_preset="eu_uk_narrow")
    assert b.save_card(CADWAIT="900").ok
    b.put(file_preset="eu_uk_long")
    assert b.card()["SF"] == "8" and b.file()["spreading_factor"] == "8"


def test_the_presets_of_the_card_are_the_hosts():
    units = {"FREQ": ("frequency", 1_000_000), "BW": ("bandwidth", 1000), "SF": ("spreading_factor", 1), "CR": ("coding_rate", 1),
             "PREAMBLE": ("preamble", 1), "POWER": ("txpower", 1), "LDRO": ("ldro", 1)}
    ours = {preset: {key: round(float({**daemon_params.STACK_DEFAULTS["meshcore"]["868"], **changed}[name]) * scale)
                     for name, (key, scale) in units.items()} for preset, changed in daemon_params.MESHCORE_PRESETS.items()}
    assert ours == {preset: {key: int(values[key]) for key, _scale in units.values()} for preset, values in RF_PRESETS.items()}


@pytest.mark.parametrize("sid, names", [("chat", {"rx_freq": "FREQ"}), ("kiss", {"rx_freq": "FREQ"})])
def test_the_card_starts_from_the_stacks_own_default(sid, names):
    stack = next(s for s in load_manifest() if s.id == sid)
    params = [p for c in stack.components for p in (*c.run_params, *(c.config_file.params if c.config_file else ()))]
    own = {p.name: p.default for p in params if p.name in names}
    assert own == {name: daemon_params.default_value(sid, "433", row) for name, row in names.items()}


def test_a_blank_voice_sync_word_is_the_default(box):
    b = box("voice")
    cfgmod.save_stack_config(b.svc._paths, "voice", {"file_sync": ""}, inst=R1)
    b.svc._invalidate_config()
    assert b.file()["433_sync"] == "0x12"                                            # a blank `433_sync=` is read as 0


def test_voices_ldro_2_is_auto_on_the_card(box):
    b = box("voice")
    b.put(file_ldro="2")
    assert b.card()["LDRO"] == "AUTO" and b.file()["433_ldro"] == "2"


# ---- a stored value is never replaced or rounded ----

@pytest.mark.parametrize("sid, key", [("meshcore", "txpower"), ("voice", "433_power")])
@pytest.mark.parametrize("power", ["0", "1", "18", "20"])
def test_a_saved_power_the_radio_refuses_is_never_replaced(box, sid, key, power):
    b = box(sid)
    b.put(**{"file_" + key.removeprefix("433_"): power})
    before = b.stored()
    assert (b.file()[key], b.card()["POWER"]) == (power, power)
    res = b.save_card(CADWAIT="900")
    assert not res.ok and "POWER" in res.summary
    assert b.stored() == before


def test_a_saved_frequency_keeps_every_hz(box):
    b = box("meshcore")
    b.put(file_frequency="869462500")
    assert (b.file()["frequency"], b.card()["FREQ"]) == ("869462500", "869.4625")
    assert b.save_card(CADWAIT="900").ok
    assert b.stored() == {"file_frequency": "869462500", "dp_CADWAIT": "900"}


@pytest.mark.parametrize("sid, key, name, old, new", [
    ("meshcore", "__f__meshcore-node__txpower", "POWER", "7", "9"), ("voice", "__f__loraham-voice__power", "POWER", "7", "9"),
    ("kiss", "__r__loraham-kiss-tnc__rx_freq", "FREQ", "433.9", "433.8")])
def test_a_value_saved_for_the_component_alone_counts_on_the_card(box, sid, key, name, old, new):
    b = box(sid)
    b.put(**{key: old})
    assert b.card()[name] == old
    assert b.save(CADWAIT="900").ok and b.stored()[key] == old
    assert b.save(**{name: new}).ok
    assert b.card()[name] == new and key not in b.stored()


def test_a_stored_value_its_config_row_refuses_gives_the_default(box):
    b = box("voice")
    b.put(file_power="22", file_freq="abc", file_sf="6")
    got = b.file()
    assert (got["433_power"], got["433_freq"], got["433_sf"]) == ("17", "434.700", "7")


@pytest.mark.parametrize("sid, name, value", [("meshcore", "FREQ", "433.775"), ("meshcore", "FREQ", "869.4625006"),
                                              ("meshcore", "FREQ", "862.9999999"), ("kiss", "FREQ", "433.1234567"),
                                              ("kiss", "FREQ", "433.7750000"), ("voice", "SYNC", "18")])
def test_the_card_refuses_what_the_config_row_refuses(box, sid, name, value):
    b = box(sid)
    res = b.save(**{name: value, "CADWAIT": "900"})
    assert not res.ok and name in res.summary
    assert b.stored() == {}


def test_meshcore_takes_no_21_dbm_on_a_meshstick(tmp_path):
    radios_fixture.write(tmp_path, (radios.Radio("r3", "stick", "meshstick-1262", "868", usb_serial="MSTICK01", high_power=True,
                                                 high_power_band="868"),))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    top = {sid: next(r["num"]["max"] for r in svc.daemon_params_view(sid, rid="r3")["rows"] if r["name"] == "POWER")
           for sid in ("meshcore", "kiss")}
    assert {sid: str(v) for sid, v in top.items()} == {"meshcore": "20", "kiss": "22"}
    assert not svc.save_daemon_params("meshcore", {"POWER": "21"}, rid="r3").ok
    assert svc.save_daemon_params("kiss", {"POWER": "21"}, rid="r3").ok


# ---- a Save changes only what differs from what the card shows ----

def test_an_unrelated_save_keeps_a_frequency_equal_to_the_presets(box):
    b = box("meshcore")
    b.put(file_frequency="869618000")
    assert b.save_card(CADWAIT="900").ok
    b.put(file_preset="eu_uk_long")
    assert b.stored()["file_frequency"] == "869618000" and b.file()["frequency"] == "869618000"


@pytest.mark.parametrize("sid, rx, tx", SPLIT)
@pytest.mark.parametrize("stored_rx, freq", [(None, None), ("433.775", None), ("433.800", "433.8")],
                         ids=["rx-unset", "rx-at-the-default", "another-spelling"])
def test_an_unchanged_frequency_keeps_the_split(box, sid, rx, tx, stored_rx, freq):
    b = box(sid)
    b.put(**({rx: stored_rx} if stored_rx else {}), **{tx: "433.900"})
    before = b.stored()
    assert b.save_card(CADWAIT="900", **({"FREQ": freq} if freq else {})).ok
    assert b.stored() == {**before, "dp_CADWAIT": "900"}


def test_an_unchanged_frequency_keeps_the_split_of_the_component_alone(box):
    b = box("kiss")
    split = {"__r__loraham-kiss-tnc__rx_freq": "433.775", "__r__loraham-kiss-tnc__tx_freq": "433.900"}
    b.put(**split)
    assert b.save_card(CADWAIT="900").ok
    assert b.stored() == {**split, "dp_CADWAIT": "900"}


@pytest.mark.parametrize("sid, rx, tx", SPLIT)
def test_a_changed_frequency_is_both_directions(box, sid, rx, tx):
    b = box(sid)
    b.put(**{rx: "433.775", tx: "433.900"})
    assert b.save_card(FREQ="433.800").ok
    assert b.stored() == {rx: "433.800", tx: "433.800"}


def test_a_changed_frequency_replaces_the_send_frequency_of_the_component_alone(box):
    b = box("kiss")
    b.put(**{"__r__loraham-kiss-tnc__tx_freq": "433.900"})
    assert b.save_card(FREQ="433.800").ok
    assert b.stored() == {"rx_freq": "433.800", "tx_freq": "433.800"}


@pytest.mark.parametrize("typed", ["869.525", "869.5250"])
def test_a_frequency_equal_to_the_presets_clears_in_any_spelling(box, typed):
    b = box("meshcore")
    b.put(file_preset="eu_uk_long", file_frequency="869618000")
    assert b.save_card(FREQ=typed).ok
    assert b.stored() == {"file_preset": "eu_uk_long"}


@pytest.mark.parametrize("stored", [{"rx_freq": "433.775"}, {"rx_freq": "433.800"}], ids=["stored", "another-one-stored"])
def test_a_seventh_decimal_is_refused_also_on_the_default_frequency(box, stored):
    b = box("kiss")
    b.put(**stored)
    res = b.save_card(FREQ="433.7750000")
    assert not res.ok and "FREQ" in res.summary
    assert b.stored() == stored


def test_a_changed_value_equal_to_the_default_clears(box):
    b = box("kiss")
    b.put(dp_CADWAIT="900")
    assert b.save_card(CADWAIT=b.rows()["CADWAIT"]["default"]).ok
    assert b.stored() == {}


def test_a_value_changed_elsewhere_is_no_change_of_an_open_card(box, monkeypatch):
    b = box("meshcom")
    assert b.save(POWER="10").ok
    shown = b.card()
    assert b.save(POWER="14").ok
    monkeypatch.setattr(radio_start, "radio_dependents", lambda svc, band, inst=None: ["meshcom@r1"])       # it runs
    res = b.svc.save_daemon_params("meshcom", {**shown, "CADWAIT": "900"}, rid="r1", shown=shown)
    assert res.ok, res.summary                        # a lower POWER would be refused while the node runs
    assert b.stored() == {"dp_POWER": "14", "dp_CADWAIT": "900"}


# ---- a running stack needs a restart ----

RUNS = {"kiss": ["loraham-kiss-tnc"], "chat": ["loraham_chat"], "voice": ["loraham_voice"],
        "meshcore": ["python", "-m", "meshcore_host", "{root}/config/files/r1/meshcore.toml"]}


def _running(box, sid, **stored):
    """Stack `sid` runs, with `stored` saved before."""
    b = box(sid)
    b.fake.cmdlines_data[555] = [a.format(root=b.tmp) for a in RUNS[sid]]
    b.put(**stored)
    assert b.svc.active_config_consumer(sid, inst=R1)[0]
    return b


def _mark(b):
    return (b.svc.restart_required(f"{b.sid}@r1") or {}).get("params", [])


@pytest.mark.parametrize("sid, name, value, param", [("meshcore", "FREQ", "869.525", "frequency"), ("meshcore", "POWER", "9", "txpower"),
                                                     ("voice", "SF", "9", "sf"), ("kiss", "SF", "9", "dp_SF"), ("chat", "FREQ", "433.9", "rx_freq")])
def test_a_changed_radio_value_marks_the_running_stack(box, sid, name, value, param):
    b = _running(box, sid)
    assert b.save_card(CADWAIT="900").ok and _mark(b) == []                          # sent live, no restart needed
    assert b.save_card(**{name: value}).ok and _mark(b) == [param]


def test_a_stopped_stack_gets_no_mark(box):
    b = box("kiss")
    assert b.save_card(SF="9").ok and _mark(b) == []


def test_a_save_that_leaves_the_running_values_as_they_are_sets_no_mark(box):
    b = _running(box, "kiss")
    assert b.svc.reset_daemon_params("kiss", rid="r1").ok and _mark(b) == []         # nothing was saved
    b.put(dp_SF=b.rows()["SF"]["default"])
    assert b.svc.reset_daemon_params("kiss", rid="r1").ok and _mark(b) == []         # the saved value was the default
    assert "dp_SF" not in b.stored()


def test_the_end_of_a_split_frequency_marks_the_running_stack(box):
    b = _running(box, "kiss", tx_freq="433.900")                                     # RX at the default
    assert b.svc.reset_daemon_params("kiss", rid="r1").ok
    assert "tx_freq" not in b.stored() and _mark(b) == ["rx_freq"]


def test_a_mark_that_cannot_be_written_saves_nothing(box, monkeypatch):
    b = _running(box, "kiss")

    def full(_paths, _targets):
        raise OSError("no space left")
    monkeypatch.setattr(cfgmod, "apply_config_transaction", full)
    res = b.save_card(SF="9")
    assert not res.ok and "could not mark the stack for restart (no space left)" in res.summary
    assert b.stored() == {}


# ---- Reset ----

@pytest.mark.parametrize("alone", [False, True], ids=["of-the-stack", "of-the-component"])
@pytest.mark.parametrize("sid, comp, saved, config", [
    ("voice", "loraham-voice", {"freq": "434.500", "power": "5", "sf": "9"}, {}),
    ("meshcore", "meshcore-node", {"frequency": "869525000", "txpower": "7"}, {"file_preset": "eu_uk_long"})])
def test_the_settings_reset_leaves_what_the_card_holds(box, sid, comp, saved, config, alone):
    card = {(f"__f__{comp}__{k}" if alone else f"file_{k}"): v for k, v in saved.items()}
    b = _running(box, sid, **card, dp_CADWAIT="900")
    before = b.file()
    b.put(**config)
    assert b.svc.reset_config(sid, inst=R1).ok
    assert b.stored() == {**card, "dp_CADWAIT": "900"} and b.file() == before
    assert not set(saved) & set(_mark(b))


def test_the_settings_reset_clears_the_frequencies_its_page_shows(box):
    b = box("kiss")
    b.put(rx_freq="433.800", tx_freq="433.900", dp_SF="9")
    assert b.svc.reset_config("kiss", inst=R1).ok
    assert b.stored() == {"dp_SF": "9"}


@pytest.mark.parametrize("sid", ["meshcom", "meshcore"])
def test_reset_names_no_value_the_stack_sets_itself(box, sid):
    res = box(sid).svc.reset_daemon_params(sid, rid="r1")
    assert res.ok and "not saved" not in res.summary, res.summary


@pytest.mark.parametrize("sid, key, saved, want", [("meshcore", "txpower", {"file_txpower": "7"}, "14"),
                                                   ("kiss", "power", {"dp_POWER": "7"}, "5")])
def test_reset_gives_meshcore_its_own_power_and_kiss_the_radios(box, sid, key, saved, want):
    b = box(sid)
    b.radio(POWER="5")
    b.put(**saved)
    assert b.file()[key] == "7"
    assert b.svc.reset_daemon_params(sid, rid="r1").ok
    assert b.file()[key] == want


def test_reset_clears_the_split_and_gives_the_stacks_channel_wait(box):
    b = box("kiss")
    b.radio(CADWAIT="900")
    b.put(rx_freq="433.775", tx_freq="433.900", dp_SF="9")
    assert b.card()["CADWAIT"] == "900"
    assert b.svc.reset_daemon_params("kiss", rid="r1").ok
    default = b.rows()["CADWAIT"]["default"]
    assert b.stored() == {"dp_CADWAIT": default} and b.card()["CADWAIT"] == default


# ---- what a stack's own program or node sets ----

@pytest.mark.parametrize("sid, freq", [("meshcore", "869.525"), ("voice", "434.500")])
def test_an_old_panel_power_or_frequency_is_not_used(box, sid, freq):
    b = box(sid)
    card, file = b.card(), b.file()
    b.put(dp_POWER="9", dp_FREQ=freq)
    assert (b.card(), b.file()) == (card, file)


def test_meshcoms_node_values_are_neither_taken_from_old_settings_nor_from_the_radio(box):
    b = box("meshcom")
    b.put(dp_SF="9")
    b.radio(TXQUEUE="0", SF="12", CADWAIT="900")
    card, sent = b.card(), b.svc._daemon_param_applies("meshcom", "r1")
    assert (card["SF"], card["TXQUEUE"], card["CADWAIT"]) == ("11", "1", "900")
    assert (sent["SF"], sent["TXQUEUE"], sent["CADWAIT"]) == ("11", "1", "900")


@pytest.mark.parametrize("sid, name, value, who", [("meshcom", "SF", "9", "MeshCom's node"), ("kiss", "MODE", "FSK", "KISS"),
                                                   ("meshtastic", "BW", "62.5", "Meshtastic's node")])
def test_a_save_names_the_value_it_leaves_to_the_stack(box, sid, name, value, who):
    b = box(sid)
    if sid == "meshtastic":
        radios_fixture.reticulum_backend(b.tmp, ["r1"], "daemon", sid=sid)
    alone = b.save(**{name: value})
    assert not alone.ok and f"{name}: not saved, {who} sets it" in alone.summary
    with_another = b.save(**{name: value, "CADWAIT": "900"})
    assert with_another.ok and f"{name}: not saved, {who} sets it" in with_another.summary
    assert {k: v for k, v in b.stored().items() if k.startswith("dp_")} == {"dp_CADWAIT": "900"}


# ---- Apply live ----

@pytest.mark.parametrize("sid, held", [("kiss", set(daemon_params.RADIO_PARAMS)), ("chat", {"FREQ"})])
def test_apply_live_leaves_the_rows_a_stack_puts_back_to_its_next_start(box, monkeypatch, sid, held):
    b = box(sid, unix_replies={"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=READY ID=r1 BOUND=- TXMODE=MANAGED\n"})
    monkeypatch.setattr(radio_start, "radio_clients", lambda svc, rid, stack: ([], True))                  # it runs
    assert b.save(FREQ="433.900", CADWAIT="900").ok
    res = b.svc.apply_daemon_params(sid, rid="r1")
    sent = {line.split()[1].split(b"=")[0].decode() for _path, line in b.fake.sent if line.startswith(b"SET ")}
    assert "CADWAIT" in sent and not sent & held
    assert set(res.data["at_start"]) == held and f"FREQ: takes effect at the next start of {sid}@r1" in res.details
    assert {n for n, r in b.rows().items() if r["at_start"]} == held


def test_reset_of_a_changed_value_marks_the_running_stack(box):
    b = _running(box, "kiss", dp_SF="9")
    assert b.svc.reset_daemon_params("kiss", rid="r1").ok and _mark(b) == ["dp_SF"]


def test_a_power_of_its_own_over_the_radios_marks_the_running_stack(box):
    b = _running(box, "kiss")
    b.radio(POWER="5")
    assert b.save_card(POWER=b.rows()["POWER"]["default"]).ok and _mark(b) == ["dp_POWER"]


def test_the_same_stack_on_another_radio_gets_no_mark(box):
    b = box("meshcore")
    radios_fixture.write(b.tmp, (radios.Radio("r1", "a", "uputronics", "868", ce="ce0"), radios.Radio("r2", "b", "uputronics", "868", ce="ce1")))
    b.svc._invalidate_config()
    b.fake.cmdlines_data[555] = [a.format(root=b.tmp).replace("/r1/", "/r2/") for a in RUNS["meshcore"]]
    assert b.save_card(POWER="9").ok and _mark(b) == []
