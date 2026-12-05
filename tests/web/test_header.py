"""The page header on every page: the title is the one home link and shows the box name (from the service); "Apps"
sits at its right end."""
from htmlq import parse

from lhpc.core import service_system


def _header(web):
    doc = parse(web().get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    return doc.within(doc.find("header", class_="site-header")[0])


def test_the_header_title_is_the_one_home_link_with_the_box_name(monkeypatch, web):
    monkeypatch.setattr(service_system.socket, "gethostname", lambda: "lab-box-1")
    hdr = _header(web)
    links = hdr.find("a")
    homes = [a for a in links if a["href"] == "/"]
    h1 = hdr.within(hdr.find("h1")[0])
    assert len(homes) == 1 and h1.find("a", class_="home") == homes, [a.text for a in links]
    assert hdr.within(homes[0]).text == "LoRaHAM Pi Control LHPC"           # the brand (long + short form) is the link
    assert [s.text for s in h1.find("span", class_="boxname")] == ["· lab-box-1"]
    assert links[-1].has_class("apps-link") and links[-1]["href"] == "/stacks"


def test_an_unreadable_hostname_leaves_the_box_name_out(monkeypatch, web):
    def unreadable():
        raise OSError("no host name")
    monkeypatch.setattr(service_system.socket, "gethostname", unreadable)
    hdr = _header(web)                                                       # the page renders (no 500)
    h1 = hdr.within(hdr.find("h1")[0])
    assert [h1.within(a).text for a in h1.find("a", class_="home")] == ["LoRaHAM Pi Control LHPC"]
    assert h1.find("span", class_="boxname") == []
