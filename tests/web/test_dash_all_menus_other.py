"""The All menus page has a second card below the tree with exactly one link, Auto-install (/auto-install),
answering 200; nothing else is added. Rendered GET."""
from htmlq import parse


def test_the_second_card_lists_the_auto_install_page(web):
    c = web()
    doc = parse(c.get("/stacks/menus").get_data(as_text=True))
    other = doc.by_id("menu-other")
    assert other is not None and other.has_class("card")
    tree = [d for d in doc.find("div", class_="card") if d is not other][0]
    assert tree.index < other.index                                        # below the tree card
    links = [(a.text, a["href"]) for a in doc.within(other).find("a")]
    assert links == [("Auto-install", "/auto-install")]
    assert all(c.get(h).status_code == 200 for _t, h in links)
