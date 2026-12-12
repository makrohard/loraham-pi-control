"""Every console script that asks the server again on a timer keeps one request in flight: a file under static/ that
holds both a timer (`setInterval` / `setTimeout`) and a `fetch(` is listed here with the guard it uses, and that guard
is in the file. On a box whose network calls hang, an unguarded poller filled the console's workers with the calls of
one page.

A whole-directory census no driven path can prove for every script (tests/README.md rule 1, exception): a new polling
script fails here until it is guarded and listed. Its behavioural twins are the browser tests
testlab/tests/browser/test_poller_in_flight.py and test_dash_polling.py, which hold a request and count the next ones."""
import re

import repo_paths

STATIC = repo_paths.REPO / "lhpc" / "adapters" / "web" / "static"
GUARDED = {                                   # file -> each poller's guard check, as it stands in the file
    "auto_install.js": ("if (inFlight || ",),
    "daemoncfg.js": ("if (panel.dvBusy)",),
    "dash.js": ("if (document.hidden || inFlight) return;", "|| r.polling ||"),   # structural check + radio cards
    "gps.js": ("|| monInFlight) return;", "|| nmeaInFlight) return;"),
    "hmac.js": ("if (inFlight) return;",),
    "logs.js": ("if (inFlight) return;",),
    "rflog.js": ("if (outGen === gen) return;",),
    "system.js": ("if (inflightCtl) return;",),
    "taskbanner.js": ("if (polling) return;",),
}
TIMER = re.compile(r"\bset(Interval|Timeout)\(")


def test_every_script_that_polls_keeps_one_request_in_flight():
    polling = sorted(p.name for p in STATIC.glob("*.js")
                     if TIMER.search(p.read_text(encoding="utf-8")) and "fetch(" in p.read_text(encoding="utf-8"))
    assert polling == sorted(GUARDED), "a polling script is not listed (or a listed one no longer polls)"
    unguarded = [(name, check) for name, checks in GUARDED.items() for check in checks
                 if check not in (STATIC / name).read_text(encoding="utf-8")]
    assert unguarded == []
