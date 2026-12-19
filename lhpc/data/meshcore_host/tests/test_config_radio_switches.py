"""`[radio] crc` and `ldro` as LHPC's panel writes them ("0", "1", "AUTO") and as a hand-written boolean: what the host then
sends to the daemon."""
from __future__ import annotations

import pytest
from meshcore_host.config import ConfigError, load_config
from meshcore_host.loraham_radio import LoRaHAMRadio

SEED = "11" * 32


def _load(tmp_path, line):
    p = tmp_path / "c.toml"
    p.write_text(f'[companion]\nname = "Chat 1"\n[identity]\nkey = "{SEED}"\n[radio]\npreset = "eu_uk_narrow"\n{line}\n')
    return load_config(p)


@pytest.mark.parametrize("line, sent", [
    ('ldro = "0"', "LDRO=0"), ('ldro = "1"', "LDRO=1"), ('ldro = "AUTO"', "LDRO=AUTO"), ("ldro = true", "LDRO=1"),
    ("ldro = false", "LDRO=0"), ("", "LDRO=0"),
    ('crc = "0"', "CRC=0"), ('crc = "1"', "CRC=1"), ("crc = true", "CRC=1"), ("crc = false", "CRC=0"), ("", "CRC=1"),
])
def test_the_switch_reaches_the_daemon(tmp_path, line, sent):
    cfg = _load(tmp_path, line)
    radio = LoRaHAMRadio(
        data_socket="/x/d.sock", config_socket="/x/c.sock", frequency=cfg.frequency, bandwidth=cfg.bandwidth,
        spreading_factor=cfg.spreading_factor, coding_rate=cfg.coding_rate, txpower=cfg.txpower, crc=cfg.crc, ldro=cfg.ldro,
        preamble=cfg.preamble, syncword=cfg.syncword, resolve_sockets=False)
    assert sent in radio._format_config_command().split()


@pytest.mark.parametrize("line", ['ldro = "maybe"', "ldro = 1", 'crc = "AUTO"', "crc = 0"])
def test_another_value_is_refused_by_name(tmp_path, line):
    name = line.split()[0]
    with pytest.raises(ConfigError, match=rf"\[radio\] {name}"):
        _load(tmp_path, line)
