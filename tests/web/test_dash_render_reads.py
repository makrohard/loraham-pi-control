"""What one dashboard render reads: the radio list and the model table are parsed once per file text, never once
per read (one render reads each hundreds of times), the models are built once per text too, and a changed file is
seen on the very next read; /proc is scanned for daemon processes once per request (one render scanned it once per
radio card and once more)."""
from __future__ import annotations

import os
import tomllib

import pytest

from lhpc.adapters.web.app import create_app
from lhpc.core import radio_models, radio_start, radios
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

_LIST = (radios.Radio("r1", "low", "loraham", "433"),
         radios.Radio("r3", "mstick", "meshstick-1262", "868", usb_serial="MSTICK01"))


@pytest.fixture
def dash(tmp_path):
    """A console over a runtime with two enabled radios (r1 433, r3 868); returns (client, radios.toml path)."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    listed = tmp_path / "config" / "radios.toml"
    listed.write_text(radios.render(_LIST))
    system = FakeSystem().system
    client = create_app(service_factory=lambda: ControllerService(system=system,
                                                                  paths=Paths(runtime_root=tmp_path))).test_client()
    return client, listed


def _parses(monkeypatch) -> list:
    """Every text tomllib parses from now on."""
    seen: list = []
    real = tomllib.loads

    def counting(text, *a, **k):
        seen.append(text)
        return real(text, *a, **k)
    monkeypatch.setattr(tomllib, "loads", counting)
    return seen


def test_two_dashboard_renders_parse_the_radio_list_and_the_model_table_at_most_once(dash, monkeypatch):
    client, listed = dash
    seen = _parses(monkeypatch)
    for _ in range(2):
        assert client.get("/").status_code == 200
    table = radio_models.TABLE.read_text(encoding="utf-8")
    assert seen.count(table) <= 1, f"the model table parsed {seen.count(table)} times"
    assert seen.count(listed.read_text()) <= 1, f"the radio list parsed {seen.count(listed.read_text())} times"


def test_a_same_size_rewrite_under_the_old_timestamp_is_seen_on_the_next_render(dash):
    """The list is rewritten in place with r3 disabled, at the same size and with the old mtime put back: a cache
    keyed on the file's inode, size and mtime would serve the stale list. The next render shows the change."""
    client, listed = dash
    assert "(r3, 868 MHz)" in client.get("/").get_data(as_text=True)
    before = os.stat(listed)
    text = listed.read_text()
    changed = text.replace('name = "mstick"', 'name = "mstik"').replace(
        'band = "868"\nenabled = true', 'band = "868"\nenabled = false')
    assert len(changed.encode()) == len(text.encode()) and changed != text
    with open(listed, "r+", encoding="utf-8") as f:          # in place: the same inode
        f.write(changed)
    os.utime(listed, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(listed)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert "(r3, 868 MHz)" not in client.get("/").get_data(as_text=True)


def test_two_dashboard_renders_build_each_radio_model_at_most_once(dash, monkeypatch):
    client, _listed = dash
    built: list = []
    real = radio_models.RadioModel

    def counting(*a, **k):
        built.append(a[0])
        return real(*a, **k)
    monkeypatch.setattr(radio_models, "RadioModel", counting)
    for _ in range(2):
        assert client.get("/").status_code == 200
    assert len(built) == len(set(built)), f"{len(built)} models built for {len(set(built))} in the table"


def test_a_change_to_one_model_table_read_never_reaches_the_next():
    first = radio_models.load()
    usb_model = next(m for m in first.values() if m.usb)
    pinned = next(m for m in first.values() if any(v.pins for v in m.variants))
    with pytest.raises(TypeError):
        usb_model.usb["vid"] = "ffff"
    with pytest.raises(TypeError):
        pinned.variants[0].pins["cs"] = 1
    first.pop(usb_model.id)
    assert usb_model.id in radio_models.load()


def test_a_rewritten_model_table_is_seen_on_the_next_read_and_a_bad_one_refused_every_time(tmp_path):
    """Each rewrite keeps the file's inode, size and mtime: only its text tells that it changed."""
    good = radio_models.TABLE.read_text(encoding="utf-8")
    table = tmp_path / "models.toml"
    table.write_text(good, encoding="utf-8")
    before = os.stat(table)

    def rewrite(text):
        with open(table, "r+", encoding="utf-8") as f:
            f.write(text)
        os.utime(table, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(table)
        assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    short = radio_models.load(table)["loraham"].short
    rewrite(good.replace(f'short = "{short}"', f'short = "{short[::-1]}"'))
    assert radio_models.load(table)["loraham"].short == short[::-1] != short
    rewrite(good.replace('transport = "spi"', 'transport = "spy"', 1))
    for _ in range(2):
        with pytest.raises(radio_models.ModelError, match="transport"):
            radio_models.load(table)
    rewrite(good)
    assert radio_models.load(table)["loraham"].short == short


def test_the_save_checks_run_with_the_callers_models_on_every_read():
    text = radios.render(_LIST)
    assert radios.load_text(text).kind == radios.VALID           # the shipped table: the list holds
    assert radios.load_text(text, {}).kind == radios.INVALID      # the same text, no models: it does not
    assert radios.load_text(text).kind == radios.VALID


def _scans(monkeypatch) -> list:
    """Every /proc daemon scan from now on."""
    seen: list = []
    real = radio_start._daemon_procs

    def counting(svc):
        seen.append(1)
        return real(svc)
    monkeypatch.setattr(radio_start, "_daemon_procs", counting)
    return seen


def test_one_dashboard_render_scans_proc_for_daemons_once(dash, monkeypatch):
    client, _listed = dash
    seen = _scans(monkeypatch)
    page = client.get("/").get_data(as_text=True)
    assert "(r1, 433 MHz)" in page and "(r3, 868 MHz)" in page          # two radio cards and the hardware list
    assert len(seen) == 1, f"{len(seen)} /proc scans in one render"


def test_every_request_scans_proc_afresh(dash, monkeypatch):
    client, _listed = dash
    seen = _scans(monkeypatch)
    for _ in range(2):
        assert client.get("/").status_code == 200
    assert len(seen) == 2, f"{len(seen)} /proc scans in two renders"
