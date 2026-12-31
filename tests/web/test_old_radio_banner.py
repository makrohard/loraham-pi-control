"""W12 (stage L5, B4 commit 4): an old `[radio]` table in config/local.toml and no hardware list shows one banner
on every console page; nothing is converted. Asserted on rendered pages."""
import htmlq
import pytest
import radios_fixture

UNREADABLE = ("config/local.toml", "lhpc/data/defaults.toml")


@pytest.mark.parametrize("local,radios_list,want", [
    ('[radio]\nhardware = "loraham"\n', False, ("[radio]",)),
    ('[radio]\nhardware = "loraham"\n', True, ()),                 # the hardware list exists: no banner
    ('[web]\nport = 8080\n', False, ()),                           # no old [radio] table
    (None, False, ()),                                             # a fresh box
    ('[radio\n', False, UNREADABLE),                              # unparsable: never "no old config"
])
@pytest.mark.parametrize("url", ["/", "/stacks"])
def test_the_old_radio_config_banner(web, tmp_path, local, radios_list, want, url):
    (tmp_path / "config").mkdir(exist_ok=True)
    if local is not None:
        (tmp_path / "config" / "local.toml").write_text(local)
    if radios_list:
        radios_fixture.write(tmp_path)
    answer = web().get(url)
    page = htmlq.parse(answer.get_data(as_text=True))
    assert answer.status_code == 200 and len(page.find("main")) == 1
    notices = page.find("div", id="old-radio-notice")
    assert len(notices) == (1 if want else 0)
    if want:
        assert [name for name in want if name not in notices[0].text] == []
        assert [c.text for c in page.within(notices[0]).find("code")] == ["lhpc hardware"]
        assert not (tmp_path / "config" / "radios.toml").exists()         # nothing converted
