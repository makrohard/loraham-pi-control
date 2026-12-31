"""DEC-W384g (K4b): with no hardware list a stack has no instance, so no pages, rows or cards; the box says so instead
of showing them silently empty: the console's banner on every page and the first line of `lhpc status` (the
service's status, which the CLI renders), one text (radio_start.NO_LIST_TEXT)."""
import pytest
import radios_fixture
from htmlq import parse

from lhpc.core import radio_daemon, radio_start
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

TEXT = ("No hardware list: add a USB stick on Add Hardware, or run lhpc hardware <setup> for a HAT (until then no "
        "stack has an instance on a radio)")


def test_the_text_is_the_decided_one():
    assert radio_start.NO_LIST_TEXT == TEXT


@pytest.mark.no_default_hardware                 # the test baseline gives every box a list (tests/conftest.py)
def test_status_names_the_missing_hardware_list_first_and_drops_it_with_a_list(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.status().details[0] == TEXT
    radios_fixture.write(tmp_path)
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert TEXT not in svc.status().details


@pytest.mark.no_default_hardware
def test_every_console_page_shows_the_banner_without_a_list_but_home_its_card(web, tmp_path):
    for url in ("/stacks", "/hardware"):
        page = parse(web().get(url).get_data(as_text=True))
        notice = page.by_id("no-list-notice")
        assert notice is not None and notice.has_class("depnote-warn"), url
        assert notice.text.replace("Hardware ,", "Hardware,") == f"{TEXT}.", url      # htmlq: a space after the link
        assert [(a["href"], a.text) for a in page.within(notice).find("a")] == [("/hardware/add", "Add Hardware")], url
    home = parse(web().get("/").get_data(as_text=True))      # Home's "No radio configured" card says it there
    assert home.by_id("radio-none") is not None and home.by_id("no-list-notice") is None
    radios_fixture.write(tmp_path)
    assert 'id="no-list-notice"' not in web().get("/").get_data(as_text=True)


@pytest.mark.no_default_hardware
def test_a_stack_that_needs_a_radio_links_the_page_that_adds_one(web):
    doc = parse(web(installed=("kiss",)).get("/stacks/kiss/menu/stack-install-kiss--actions").get_data(as_text=True))
    (box,) = [n for n in doc.within(doc.by_id("stack-install-kiss--actions")).find("div", class_="depnote")
              if "no enabled radio in the hardware list" in n.text]
    assert [a["href"] for a in doc.within(box).find("a")] == ["/hardware"]


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("local,want", [('[radio]\nmode = "dual"\n', radio_daemon.OLD_CONFIG_TEXT),       # W12
                                        ("[radio\n", f"{radio_daemon.OLD_CONFIG_UNREADABLE}; compare with LHPC's own lhpc/data/defaults.toml")],
                         ids=["W12", "unreadable"])
def test_an_old_radio_config_names_itself_not_the_missing_list(tmp_path, local, want):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text(local)
    assert radio_start.no_list_notice(Paths(runtime_root=tmp_path)) == want
    details = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path)).status().details
    assert details[0] == want
    assert not any("add a USB stick" in d for d in details)


@pytest.mark.no_default_hardware
def test_a_settings_save_without_a_radio_is_refused_with_the_link_to_add_hardware(web, csrf, tmp_path):
    client = web()
    r = client.post("/stacks/meshcore/config", data={"_csrf": csrf(client, "/stacks?cfg=meshcore"), "f_node_name": "ABC1"},
                    follow_redirects=True)
    assert r.status_code == 200
    page = parse(r.get_data(as_text=True))
    (result,) = [d for d in page.find("div") if d.has_class("panel-result")]
    assert "choose the radio hardware first" in result.text and result.has_class("depnote-warn")
    assert [a["href"] for a in page.within(result).find("a")] == ["/hardware/add"]
    assert not (tmp_path / "config" / "stacks" / "meshcore.toml").exists()
