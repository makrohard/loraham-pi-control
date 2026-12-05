"""The page header and footer on every page: the header title is the one home link and shows the box name (from the
service), "Apps" sits at its right end; the footer's version links to the controller's update section."""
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


def test_the_footer_has_no_home_link_and_the_version_links_to_update(web):
    client = web()
    doc = parse(client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    foot = doc.within(doc.find("footer", class_="site-footer")[0])
    assert [a["href"] for a in foot.find("a") if a["href"] == "/"] == []
    assert [a["href"] for a in foot.find("a", class_="ver")] == ["/stacks#controller-update"]
    assert [a.text for a in foot.find("a") if a["href"] == "https://github.com/makrohard/loraham-pi-control"] == ["GitHub"]
    assert len(foot.find("button", class_="theme-toggle")) == 1
    apps = parse(client.get("/stacks", headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    assert apps.by_id("controller-update") is not None                      # the link's target is on Apps
