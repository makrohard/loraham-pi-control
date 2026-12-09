"""The page head of base.html, which every console page extends: it names a tab icon that the console
serves, so a browser does not ask for a missing /favicon.ico (a console error on every page)."""
import xml.etree.ElementTree as ET

from htmlq import parse


def test_the_base_page_head_names_an_icon_that_is_served(web):
    client = web()
    doc = parse(client.get("/").get_data(as_text=True))
    icons = doc.find("link", rel="icon")
    assert len(icons) == 1, icons
    resp = client.get(icons[0]["href"])
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    assert ET.fromstring(resp.get_data()).tag == "{http://www.w3.org/2000/svg}svg"
