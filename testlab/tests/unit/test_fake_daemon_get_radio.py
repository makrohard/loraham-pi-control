"""The lab's fake daemon answers the Meshtastic bridge's read-back. The bridge (v0.1.2) sends one RF
SET and then `GET RADIO`, and lets meshtasticd transmit only when every key it set reads back equal with
RADIO=READY (loraham_mt/radio.py readback_difference); without `GET RADIO` the daemon leg never gets a ready bridge."""
import importlib.machinery
import importlib.util

import pytest

# The bridge's own SET for LongFast on EU 868 at 10 dBm (radio.plan at v0.1.2), and its read-back rule's keys.
BRIDGE_SET = "SET MODE=LORA FREQ=869.525 SF=11 BW=250 CR=5 SYNC=0x2B PREAMBLE=16 CRC=1 LDRO=AUTO POWER=10"


@pytest.fixture
def fake(tmp_path, monkeypatch):
    from lhpc_testlab import data_path
    path = str(data_path("loraham-daemon-fake", "loraham_daemon", "loraham_daemon"))
    loader = importlib.machinery.SourceFileLoader("loraham_daemon_fake", path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    monkeypatch.setenv("LORAHAM_RUNTIME_DIR", str(tmp_path / "root" / "run" / "loraham"))
    return mod.Fake("868", "r1")


def test_get_radio_reads_back_what_the_bridges_set_left(fake):
    assert fake.conf_line("GET RADIO") == "RADIO RADIO=READY MODE=LORA\n"          # control: nothing set yet
    assert fake.conf_line(BRIDGE_SET) == "OK\n"
    assert fake.conf_line("GET RADIO") == ("RADIO RADIO=READY MODE=LORA FREQ=869.525 SF=11 BW=250 CR=5 SYNC=0X2B "
                                           "PREAMBLE=16 CRC=1 LDRO=AUTO POWER=10\n")


def test_get_radio_names_a_radio_that_is_not_ready(fake, monkeypatch):
    monkeypatch.setattr(fake, "radio_state", lambda: "FAILED")
    assert fake.conf_line("GET RADIO") == "RADIO RADIO=FAILED MODE=LORA\n"
