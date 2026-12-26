"""The copy button on a console served over plain http: the browser has no clipboard API there, the page's own copy of
the rendered text takes its place (static/copy.js)."""
STORED = "s3cret-shown-here"


def _password_page(flask_page, tmp_path, **options):
    path = tmp_path / "state" / "r1" / "graywolf" / "graywolf-admin.txt"
    path.parent.mkdir(parents=True)
    path.write_text(STORED + "\n")
    path.chmod(0o600)
    page, _posts = flask_page(path="/stacks/graywolf/menu/stack-password-graywolf", installed=("graywolf",),
                              init_script="Object.defineProperty(navigator, 'clipboard', {value: undefined});", **options)
    return page, page.locator('button[data-copy="uipw-graywolf"]')


def _masked(page):
    return page.evaluate("document.getElementById('uipw-graywolf').classList.contains('masked')")


def test_copy_password_copies_the_password_not_its_dots(flask_page, tmp_path):
    page, copy = _password_page(flask_page, tmp_path)
    copy.click()
    page.wait_for_function("(b) => b.textContent.includes('copied')", arg=copy.element_handle())
    page.evaluate("document.body.appendChild(document.createElement('textarea')).focus()")
    page.keyboard.press("Control+V")
    assert page.input_value("body > textarea") == STORED
    assert _masked(page)                                              # hidden again


def test_a_copy_leaves_the_password_hidden_or_shown_as_it_was(flask_page, tmp_path):
    page, copy = _password_page(flask_page, tmp_path)
    page.evaluate("() => { document.execCommand = () => { throw new Error('no copy'); }; }")
    copy.click()
    assert _masked(page) and "copied" not in copy.text_content()      # a copy that fails hides it again, and says nothing
    page.locator('button[data-reveal="uipw-graywolf"]').click()
    copy.click()
    assert not _masked(page)                                          # shown by the operator: stays shown


def test_the_button_is_called_copy_before_and_after_a_copy(flask_page, tmp_path):
    page, copy = _password_page(flask_page, tmp_path, clock="paused")
    before = copy.text_content()
    copy.click()
    said = copy.text_content()
    page.clock.run_for(2000)
    assert "copied" in said and copy.text_content() == before and before.split()[-1] == "copy"
