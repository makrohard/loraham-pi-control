"""The eye of a password (static/copy.js), in a real browser: it shows and hides what is typed in a field, or a stack's stored
password; a field is hidden again when its form is sent."""
from __future__ import annotations

import pytest

from lhpc.core import ap_switch
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

BACKUP = "/stacks/controller/menu/controller-backup"


def _eye(page, id_):
    return page.locator(f'button[data-reveal="{id_}"]')


def _says(eye):
    return eye.get_attribute("aria-label"), eye.get_attribute("title"), eye.locator("svg:visible").get_attribute("class")


SHOW, HIDE = ("Show the password", "Show the password", "open"), ("Hide the password", "Hide the password", "crossed")


def test_the_eye_shows_the_typed_password_until_it_is_pressed_again_or_the_form_is_sent(flask_page):
    page, posts = flask_page(path=BACKUP)
    field, other, eye = page.locator("#backup-password"), page.locator("#backup-password-again"), _eye(page, "backup-password")
    field.fill("typed here")
    assert field.get_attribute("type") == "password" and _says(eye) == SHOW
    eye.click()
    assert field.get_attribute("type") == "text" and _says(eye) == HIDE and field.input_value() == "typed here"
    assert field.get_attribute("autocomplete") == "off"                # else Chrome keeps the shown text in its session file
    assert other.get_attribute("type") == "password" and _says(_eye(page, "backup-password-again")) == SHOW
    eye.press("Space")                                                 # by keyboard too
    assert field.get_attribute("type") == "password" and _says(eye) == SHOW
    eye.click()
    assert field.get_attribute("type") == "text" and posts == []       # the eye sends nothing
    page.evaluate("() => window.addEventListener('submit', e => e.preventDefault())")      # the page stays, to be looked at
    field.evaluate("f => f.form.requestSubmit()")
    assert field.get_attribute("type") == "password" and _says(eye) == SHOW and field.input_value() == "typed here"


@pytest.mark.parametrize("width", [1280, 390])
def test_the_eye_stands_inside_its_field(flask_page, width):
    page, _posts = flask_page(path=BACKUP, context_options={"viewport": {"width": width, "height": 900}})
    for id_ in ("backup-password", "backup-password-again", "restore-password"):
        box, eye = page.locator("#" + id_).bounding_box(), _eye(page, id_).bounding_box()
        assert box["x"] < eye["x"] and eye["x"] + eye["width"] <= box["x"] + box["width"] + 1, (id_, box, eye)
        assert box["y"] - 1 <= eye["y"] and eye["y"] + eye["height"] <= box["y"] + box["height"] + 1, (id_, box, eye)
        if width == 390:
            assert min(eye["width"], eye["height"]) >= 44, (id_, eye)


@pytest.mark.parametrize("width", [1280, 390])
def test_the_hint_in_the_join_password_field_is_not_cut(flask_page, monkeypatch, width):
    monkeypatch.setattr(ControllerService, "_network_authorized", lambda self: True)
    monkeypatch.setattr(ap_switch, "actions", lambda svc: {"connect"})
    monkeypatch.setattr(ControllerService, "network_connect", lambda self, **kw: ActionResult(True, "Join 'Club'?", data={}))
    page, _posts = flask_page(path=BACKUP, run_posts=True, context_options={"viewport": {"width": width, "height": 900}})
    with page.expect_navigation():
        page.evaluate("""() => { const f = document.querySelector('input[name=_csrf]').form; f.action = '/network/connect';
                                 f.innerHTML = f.querySelector('input[name=_csrf]').outerHTML + '<input name="ssid" value="Club">';
                                 HTMLFormElement.prototype.submit.call(f); }""")
    needs, has = page.locator("#network-join-psk").evaluate("""e => {
        const s = getComputedStyle(e), c = document.createElement('canvas').getContext('2d'); c.font = s.font;
        const beside = ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth'];   // clientWidth: not the same in every Chrome
        return [c.measureText(e.placeholder).width, beside.reduce((room, k) => room - parseFloat(s[k]), e.offsetWidth)]; }""")
    assert 0 < needs <= has


def test_without_scripts_the_field_is_a_plain_hidden_one(flask_page):
    page, _posts = flask_page(path=BACKUP, context_options={"java_script_enabled": False})
    field = page.locator("#restore-password")
    assert field.is_visible() and field.get_attribute("type") == "password"
    assert _eye(page, "restore-password").count() == 1 and not _eye(page, "restore-password").is_visible()


def test_the_eye_of_a_stored_password_unmasks_it(flask_page, tmp_path):
    path = tmp_path / "state" / "r1" / "graywolf" / "graywolf-admin.txt"
    path.parent.mkdir(parents=True)
    path.write_text("s3cret-shown-here\n")
    path.chmod(0o600)
    page, _posts = flask_page(path="/stacks/graywolf/menu/stack-password-graywolf", installed=("graywolf",))
    stored, eye = page.locator("#uipw-graywolf"), _eye(page, "uipw-graywolf")
    disc = "e => getComputedStyle(e).webkitTextSecurity"
    assert stored.evaluate(disc) == "disc" and _says(eye) == SHOW
    eye.click()
    assert stored.evaluate(disc) == "none" and _says(eye) == HIDE
    eye.click()
    assert stored.evaluate(disc) == "disc" and _says(eye) == SHOW
