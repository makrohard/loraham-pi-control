"""Renewing a client certificate in a real browser: the browser that uses the certificate may load nothing after the
answer, and a second click must not take the answer away."""
from __future__ import annotations

import pytest

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

RENEW = "form[data-busy-form] button[type=submit]"


@pytest.fixture()
def asked(tmp_path, flask_page):
    """ask(**flask_page options) -> (the renew page of the active certificate "phone" with both boxes ticked, the POSTs
    sent so far)."""
    def ask(**options):
        svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
        assert svc.webserver_init().ok and svc.webserver_cert_issue("phone", "first", True).ok
        page, posts = flask_page(path="/stacks/controller/menu/webserver-row--certificates--client", run_posts=True,
                                 **options)
        page.click("table.certs button:text-is('Renew')")
        page.check("input[name=confirmed]")
        page.check("input[name=accept_unverified_clock]")
        posts.clear()
        return page, posts
    return ask


def test_the_file_is_saved_though_the_browser_gets_nothing_after_the_renewal(asked, tmp_path):
    """The renewal's POST passes; every request after it fails, the answer's own style sheet and script too."""
    page, posts = asked(allowed_errors=[("Failed to load resource", ".*")])
    sent = []

    def only_the_renewal(route, request):
        if request.method == "POST" and not sent:
            sent.append(request.url)
            route.fallback()                                     # to the console
        else:
            route.abort()                                        # the old certificate is refused from now on
    page.route("**/*", only_the_renewal)
    page.click(RENEW)
    page.wait_for_selector("#one-time-passphrase")
    assert len(page.inner_text("#one-time-passphrase")) >= 20
    with page.expect_download() as saved:
        page.click("a[download]")
    assert saved.value.suggested_filename == "phone.p12"
    with open(saved.value.path(), "rb") as got:
        assert got.read() == (tmp_path / "config/tls/exports/phone.p12").read_bytes()
    assert [path for path, _data in posts] == ["/webserver/cert"] and len(sent) == 1


def test_a_second_click_sends_nothing_and_the_answer_still_shows(asked):
    """The button is disabled at the first click, so a click right after it sends nothing."""
    page, posts = asked()
    button = page.evaluate("""s => { const b = document.querySelector(s); b.click();
                                     const first = [b.textContent, b.disabled]; b.click(); return first; }""", RENEW)
    assert button == ["Renewing…", True]
    page.wait_for_selector("#one-time-passphrase")
    assert page.is_visible("a[download]") and len(posts) == 1


def test_a_click_while_the_renewal_is_still_held_sends_nothing(asked):
    """The renewal's POST is held unanswered and the button is clicked again a second later, as on a slow box: nothing
    more is sent, and the answer shows once the POST goes on. The clicks are mouse clicks: an evaluate waits for the
    held navigation."""
    page, posts = asked()
    box = page.locator(RENEW).bounding_box()
    held, sent = [], []

    def hold_the_renewal(route, request):
        if request.method == "POST":
            sent.append(request.url)
        if request.method == "POST" and not held:
            held.append(route)                                   # left unanswered until the second click is done
        else:
            route.fallback()
    page.route("**/*", hold_the_renewal)
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    for _ in range(100):                                         # up to 5 s for the POST to reach the route
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    page.wait_for_timeout(1000)                                  # a second later, the POST still held
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    with page.expect_response(lambda response: response.request.method == "POST"):
        held[0].fallback()                                       # to the console
    assert len(sent) == 1 and len(posts) == 1, sent
    page.wait_for_selector("#one-time-passphrase")
    assert page.is_visible("a[download]")
