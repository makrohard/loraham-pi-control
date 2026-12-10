"""A refusal by name (a band where a radio belongs, an empty or unknown radio, a save without its radio) is sent as
plain text: its text can hold what the request sent, and a browser must never read that as markup. Driven through
the console's routes; the per-route tests keep each refusal's status and wording."""
import pytest
import radios_fixture

from lhpc.core import radios

ROWS = (radios.Radio("r1", "a", "uputronics", "433", ce="ce0"), radios.Radio("r2", "b", "uputronics", "433", ce="ce1"))
SENT = "<b>q</b>"


@pytest.mark.parametrize("method, path, form, status", [
    ("get", "/stacks?band=433", {}, 400),                                       # a page's band
    ("get", "/stacks?radio=", {}, 400),                                         # a page's empty radio
    ("post", "/action", {"op": "install", "target": "kiss", "band": "433"}, 400),  # a stack-wide action's band
    ("get", "/logs/loraham-kiss-tnc?radio=r1&band=433", {}, 400),               # a log view's band
    ("get", f"/logs/loraham-kiss-tnc?radio={SENT}", {}, 404),                   # a log link's unknown radio
    ("get", f"/api/logs/loraham-kiss-tnc?radio={SENT}", {}, 404),               # the log poller's unknown radio
    ("post", "/stacks/chat/config", {"radio": SENT, "f_call": "DL1ABC"}, 404),  # a settings save's unknown radio
    ("post", "/stacks/chat/config", {"radio": "r2", "band": "433", "f_call": "DL1ABC"}, 400),  # a save's band
    ("post", "/stacks/chat/config", {"f_call": "DL1ABC"}, 400),                 # a save without its radio
])
def test_a_refusal_is_sent_as_plain_text_and_echoes_what_was_sent_literally(web, csrf, tmp_path, method, path, form,
                                                                            status):
    radios_fixture.write(tmp_path, ROWS)
    c = web()
    r = c.get(path) if method == "get" else c.post(path, data={"_csrf": csrf(c, "/stacks?cfg=chat"), **form})
    assert (r.status_code, r.mimetype) == (status, "text/plain")
    if SENT in path or SENT in form.values():
        assert SENT in r.get_data(as_text=True)                  # served as sent: never rendered, never escaped
